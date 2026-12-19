#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
CoolerMon - Monitor genérico de temperaturas y ventiladores.

Comandos:
    coolermon start
    coolermon status
    coolermon
    coolermon history
    coolermon stop
"""

from argparse import ArgumentParser
from datetime import datetime
from json import dump, load
from os import environ, getpid, getuid, kill
from pathlib import Path
from re import compile
from shutil import get_terminal_size
from signal import SIGINT, SIGTERM, signal
from subprocess import CalledProcessError, DEVNULL, Popen, run
from sys import argv, executable, stdout
from time import monotonic, sleep


# Configuración

INTERVAL = 5
HISTORY_INTERVAL = 1800

RUNTIME_DIR = Path(
    environ.get("XDG_RUNTIME_DIR", f"/run/user/{getuid()}")
) / "coolermon"

PID_FILE = RUNTIME_DIR / "coolermon.pid"
STATE_FILE = RUNTIME_DIR / "state.json"
RECORDS_FILE = RUNTIME_DIR / "records.json"
HISTORY_FILE = RUNTIME_DIR / "history.json"


# Colores ANSI

RESET = "\033[0m"
BOLD = "\033[1m"
DIM = "\033[2m"
CYAN = "\033[36m"
YELLOW = "\033[33m"
GREEN = "\033[32m"
RED = "\033[31m"

COLORS = stdout.isatty()


def color(text, code):
    """Aplica color ANSI cuando la salida es una terminal."""

    if COLORS:
        return f"{code}{text}{RESET}"

    return text


# Expresiones regulares

SENSOR_PATTERN = compile(
    r"^\s*(?P<label>[^:]+):\s*"
    r"(?P<value>[+-]?\d+(?:\.\d+)?)\s*"
    r"(?P<unit>°C|°F|RPM)"
    r"(?P<rest>.*)$"
)

LOW_PATTERN = compile(
    r"\blow\s*=\s*([+-]?\d+(?:\.\d+)?)\s*(°C|°F)"
)

HIGH_PATTERN = compile(
    r"\bhigh\s*=\s*([+-]?\d+(?:\.\d+)?)\s*(°C|°F)"
)

HWMON_INDEX_PATTERN = compile(r"temp(\d+)_input$")
TEMP_INDEX_PATTERN = compile(r"temp(\d+)")


def now():
    """Devuelve la fecha y hora local."""

    return datetime.now().astimezone()


def timestamp(value=None):
    """Convierte una fecha en texto ISO."""

    if value is None:
        value = now()

    return value.isoformat(timespec="seconds")


def format_time(value):
    """Devuelve la hora de una fecha ISO."""

    return datetime.fromisoformat(value).strftime("%H:%M:%S")


def read_sensors():
    """Obtiene las lecturas de lm-sensors."""

    result = run(
        ["sensors"],
        capture_output=True,
        text=True,
        check=True,
    )

    return result.stdout


def read_hwmon():
    """
    Obtiene la disponibilidad de los canales de temperatura.

    Consulta:
        tempN_input
        tempN_enable
        tempN_label
    """

    availability = {}
    root = Path("/sys/class/hwmon")

    if not root.exists():
        return availability

    for device in root.glob("hwmon*"):

        try:
            chip = (device / "name").read_text(
                encoding="utf-8"
            ).strip().lower()

        except OSError:
            continue

        for input_file in device.glob("temp*_input"):

            match = HWMON_INDEX_PATTERN.search(input_file.name)

            if not match:
                continue

            index = match.group(1)
            enable_file = device / f"temp{index}_enable"
            label_file = device / f"temp{index}_label"

            enabled = True

            if enable_file.exists():

                try:
                    enabled = (
                        enable_file.read_text(
                            encoding="utf-8"
                        ).strip() == "1"
                    )

                except OSError:
                    enabled = None

            availability[(chip, f"temp{index}")] = enabled

            if label_file.exists():

                try:
                    label = label_file.read_text(
                        encoding="utf-8"
                    ).strip().casefold()

                    availability[(chip, label)] = enabled

                except OSError:
                    pass

    return availability


def check_hwmon(chip, label, availability):
    """Comprueba si existe información de disponibilidad."""

    chip_name = chip.split("-")[0].lower()
    sensor_name = label.casefold()

    result = availability.get((chip_name, sensor_name))

    if result is not None:
        return result

    match = TEMP_INDEX_PATTERN.search(sensor_name)

    if match:
        return availability.get(
            (chip_name, f"temp{match.group(1)}")
        )

    return None



def parse_sensors(output, availability):
    """Extrae y valida temperaturas y velocidades."""

    readings = {
        "temperatures": {},
        "fans": {},
    }

    chip = "unknown"

    for line in output.splitlines():

        if not line.strip():
            continue

        # Los encabezados de chips no contienen dos puntos.
        if ":" not in line:
            chip = line.strip()
            continue

        match = SENSOR_PATTERN.search(line)

        if not match:
            continue

        label = match.group("label").strip()
        value = float(match.group("value"))
        unit = match.group("unit")
        rest = match.group("rest")

        name = f"{chip}/{label}"

        # Temperaturas.
        if unit in ("°C", "°F"):

            low_match = LOW_PATTERN.search(rest)
            high_match = HIGH_PATTERN.search(rest)

            if low_match and high_match:

                low_unit = low_match.group(2)
                high_unit = high_match.group(2)

                if low_unit == unit and high_unit == unit:

                    low = float(low_match.group(1))
                    high = float(high_match.group(1))

                    if low == high:

                        if high < 0:
                            high *= -1
                        else:
                            low *= -1

                    if value < low:
                        continue

            enabled = check_hwmon(
                chip,
                label,
                availability,
            )

            if enabled is False:
                continue

            readings["temperatures"][name] = {
                "value": value,
                "unit": unit,
            }

        # Ventiladores.
        elif unit == "RPM":

            if value <= 0:
                continue

            readings["fans"][name] = {
                "value": value,
                "unit": unit,
            }

    return readings


def read_json(filename, default):
    """Lee un archivo JSON."""

    try:

        with filename.open(encoding="utf-8") as file:
            return load(file)

    except (OSError, ValueError):
        return default


def write_json(filename, data):
    """Escritura atómica de archivos JSON."""

    temporary = filename.with_name(
        f"{filename.name}.{getpid()}.tmp"
    )

    with temporary.open("w", encoding="utf-8") as file:

        dump(
            data,
            file,
            indent=4,
            ensure_ascii=False,
        )

    temporary.replace(filename)


def update_maximum(records, readings, current_time):
    """Actualiza los máximos de un conjunto de sensores."""

    changed = False

    for name, reading in readings.items():

        value = reading["value"]
        unit = reading["unit"]

        previous = records.get(name)

        if previous is None or value > previous["value"]:

            records[name] = {
                "value": value,
                "unit": unit,
                "time": current_time,
            }

            changed = True

    return changed


def update_records(readings, current_time):
    """Actualiza los récords generales."""

    records = read_json(
        RECORDS_FILE,
        {
            "temperatures": {},
            "fans": {},
        },
    )

    changed = False

    for category in ("temperatures", "fans"):

        if update_maximum(
            records[category],
            readings[category],
            current_time,
        ):
            changed = True

    if changed:
        write_json(RECORDS_FILE, records)


def new_period(start):
    """Crea un nuevo período de historial."""

    return {
        "start": timestamp(start),
        "end": None,
        "temperatures": {},
        "fans": {},
    }


def update_period(period, readings, current_time):
    """Actualiza los máximos del período actual."""

    for category in ("temperatures", "fans"):

        update_maximum(
            period[category],
            readings[category],
            current_time,
        )


def save_period(period, end):
    """Guarda un período terminado."""

    if not period["temperatures"] and not period["fans"]:
        return

    period["end"] = timestamp(end)

    history = read_json(HISTORY_FILE, [])
    history.append(period)

    write_json(HISTORY_FILE, history)


def update_state(mode, started):
    """Guarda el estado del monitor."""

    write_json(
        STATE_FILE,
        {
            "pid": getpid(),
            "mode": mode,
            "started": started,
        },
    )


def process_running(pid):
    """Comprueba si el proceso existe y corresponde a CoolerMon."""

    try:
        kill(pid, 0)

    except ProcessLookupError:
        return False

    except PermissionError:
        return True

    cmdline = Path(f"/proc/{pid}/cmdline")

    try:
        command = cmdline.read_bytes().decode(
            errors="replace"
        )

        return (
            str(Path(__file__).resolve()) in command
            and "_daemon" in command
        )

    except OSError:
        return True


def get_active_pid():
    """Obtiene el PID activo o elimina archivos obsoletos."""

    try:
        pid = int(PID_FILE.read_text(encoding="utf-8"))

    except (OSError, ValueError):
        return None

    if process_running(pid):
        return pid

    PID_FILE.unlink(missing_ok=True)
    STATE_FILE.unlink(missing_ok=True)

    return None



def show_records():
    """Muestra los récords agrupados por chip."""

    records = read_json(
        RECORDS_FILE,
        {
            "temperatures": {},
            "fans": {},
        },
    )

    today = now().date()

    def show_category(title, category, unit_color, decimals):
        print(color(f"{title}", BOLD + CYAN))
        print(color("-" * 55, DIM))

        sensors = records[category]

        if not sensors:
            print("Sin registros.")
            return

        # Agrupar sensores por chip.
        chips = {}

        for name, record in sensors.items():

            chip, sensor = name.split("/", 1)

            chips.setdefault(chip, {})[sensor] = record

        # Mostrar chips y sus sensores.
        for chip, readings in sorted(chips.items()):

            print(color(chip, CYAN))

            name_width = max(
                len(name) for name in readings
            )

            for name, record in sorted(readings.items()):

                value = record["value"]
                unit = record.get(
                    "unit",
                    "°C" if category == "temperatures" else "RPM",
                )

                moment = datetime.fromisoformat(record["time"])

                if moment.date() == today:
                    time_text = moment.strftime("%H:%M:%S")
                else:
                    time_text = moment.strftime(
                        "%d-%m-%Y %H:%M:%S"
                    )

                if category == "fans":
                    value_text = f"{value:>7.0f} {unit}"
                else:
                    value_text = f"{value:>7.{decimals}f} {unit}"

                print(
                    f"  {name:<{name_width}} "
                    f"{color(value_text, unit_color)} "
                    f"| {time_text}"
                )

    show_category(
        "Temperaturas máximas",
        "temperatures",
        YELLOW,
        1,
    )

    show_category(
        "Ventiladores máximos",
        "fans",
        GREEN,
        0,
    )


def show_status():
    """Muestra exclusivamente el estado."""

    pid = get_active_pid()

    if pid is None:

        print("CoolerMon: desactivo")
        print("History: desactivo")
        print(f"Intervalo: {INTERVAL} segundos")
        print("Desde: --")

        return

    state = read_json(STATE_FILE, {})
    mode = state.get("mode", "normal")

    print("CoolerMon: activo")
    print(
        "History: "
        + ("activo" if mode == "history" else "desactivo")
    )
    print(f"Intervalo: {INTERVAL} segundos")
    print(f"Desde: {state.get('started', '--')}")


def short_time(value):
    """Devuelve la hora sin cero inicial."""

    return f"{value.hour}:{value.minute:02d}"


def period_title(period):
    """Genera el título del período."""

    start = datetime.fromisoformat(period["start"])
    end = datetime.fromisoformat(period["end"])

    start_date = start.strftime("%d-%m-%Y")
    end_date = end.strftime("%d-%m-%Y")

    if start.date() == end.date():

        return (
            f"Período: {start_date} "
            f"{short_time(start)} - {short_time(end)}"
        )

    return (
        f"Período: {start_date} {short_time(start)} - "
        f"{end_date} {short_time(end)}"
    )



def format_card(period, terminal_width):
    """Construye una tabla de historial agrupada por chip."""

    title = period_title(period)

    def group_sensors(records):
        chips = {}

        for name, record in records.items():
            chip, sensor = name.split("/", 1)
            chips.setdefault(chip, {})[sensor] = record

        return chips

    temperatures = group_sensors(period["temperatures"])
    fans = group_sensors(period["fans"])

    contents = [
        (title, CYAN + BOLD),
        ("", None),
        ("Temperaturas máximas", CYAN + BOLD),
    ]

    def add_sensors(chips, category):

        for chip, sensors in sorted(chips.items()):

            contents.append((chip, CYAN))

            name_width = max(
                len(name) for name in sensors
            )

            for name, record in sorted(sensors.items()):

                value = record["value"]
                time_text = format_time(record["time"])

                if category == "temperatures":

                    unit = record.get("unit", "°C")
                    value_text = f"{value:>7.1f} {unit}"
                    unit_color = YELLOW

                else:

                    unit = record.get("unit", "RPM")
                    value_text = f"{value:>7.0f} {unit}"
                    unit_color = GREEN

                line = (
                    f"  {name:<{name_width}} "
                    f"{value_text} {time_text}"
                )

                contents.append((line, unit_color))

    add_sensors(temperatures, "temperatures")

    contents.extend([
        ("", None),
        ("Ventiladores máximos", CYAN + BOLD),
    ])

    add_sensors(fans, "fans")

    # Espacio antes del borde inferior.
    contents.append(("", None))

    # Calcular el ancho necesario para el contenido.
    content_width = max(
        (len(text) for text, code in contents),
        default=36,
    )

    width = min(
        max(39, content_width + 2),
        max(20, terminal_width - 2),
    )

    inner = width - 2

    def fit(value):
        return value[:inner].ljust(inner)

    lines = [
        color("┌" + "─" * inner + "┐", DIM)
    ]

    for text, code in contents:

        visible = fit(text)

        if code:
            visible = color(visible, code)

        lines.append(
            color("│", DIM)
            + visible
            + color("│", DIM)
        )

    lines.append(
        color("└" + "─" * inner + "┘", DIM)
    )

    return lines, width


def show_history():
    """Muestra las tablas del historial con distribución flexible."""

    history = read_json(HISTORY_FILE, [])

    if not history:
        print("Todavía no hay períodos registrados.")
        return

    terminal_width = get_terminal_size((80, 24)).columns

    cards = [
        format_card(period, terminal_width)
        for period in history
    ]

    rows = []
    current_row = []
    used_width = 0
    gap = 2

    for card, width in cards:

        if (
            current_row
            and used_width + gap + width > terminal_width
        ):
            rows.append(current_row)
            current_row = []
            used_width = 0

        current_row.append((card, width))

        if used_width:
            used_width += gap

        used_width += width

    if current_row:
        rows.append(current_row)

    print(color("CoolerMon History\n", BOLD + CYAN))

    for row in rows:

        height = max(len(card) for card, width in row)

        for index in range(height):

            output = []

            for card, width in row:

                if index < len(card):
                    line = card[index]
                else:
                    line = " " * width

                output.append(line)

            print((" " * gap).join(output))


def run_monitor(mode):
    """Proceso de monitoreo en segundo plano."""

    RUNTIME_DIR.mkdir(parents=True, exist_ok=True)

    try:

        with PID_FILE.open("x", encoding="utf-8") as file:
            file.write(str(getpid()))

    except FileExistsError:

        if get_active_pid() is not None:
            return

        PID_FILE.unlink(missing_ok=True)

        with PID_FILE.open("x", encoding="utf-8") as file:
            file.write(str(getpid()))

    started = now()
    update_state(mode, started.strftime("%H:%M:%S"))

    running = True

    def stop_monitor(signum, frame):
        nonlocal running
        running = False

    signal(SIGTERM, stop_monitor)
    signal(SIGINT, stop_monitor)

    next_reading = monotonic()
    next_history = monotonic() + HISTORY_INTERVAL

    period = new_period(started) if mode == "history" else None

    try:

        while running:

            try:

                output = read_sensors()
                availability = read_hwmon()

                readings = parse_sensors(
                    output,
                    availability,
                )

                current = now()
                current_time = timestamp(current)

                update_records(readings, current_time)

                if mode == "history":

                    update_period(
                        period,
                        readings,
                        current_time,
                    )

                    if monotonic() >= next_history:

                        save_period(period, current)

                        period = new_period(current)

                        next_history += HISTORY_INTERVAL

                        while next_history <= monotonic():
                            next_history += HISTORY_INTERVAL

            except (
                CalledProcessError,
                FileNotFoundError,
                OSError,
            ):
                pass

            next_reading += INTERVAL

            delay = next_reading - monotonic()

            if delay > 0:
                sleep(delay)

            else:
                next_reading = monotonic()

    finally:

        if mode == "history" and period is not None:
            save_period(period, now())

        PID_FILE.unlink(missing_ok=True)
        STATE_FILE.unlink(missing_ok=True)


def start_monitor(mode):
    """Inicia el proceso en segundo plano."""

    RUNTIME_DIR.mkdir(parents=True, exist_ok=True)

    active_pid = get_active_pid()

    if active_pid is not None:

        state = read_json(STATE_FILE, {})
        current_mode = state.get("mode", "normal")

        if mode == "history" and current_mode == "history":
            show_history()
            return

        print(
            color(
                f"Error: CoolerMon ya está activo en modo {current_mode}.",
                RED,
            )
        )

        print("Ejecutá 'coolermon stop' para cambiar de modo.")

        return

    try:
        read_sensors()

    except (
        CalledProcessError,
        FileNotFoundError,
        OSError,
    ) as error:
        print(color(f"Error al ejecutar sensors: {error}", RED))
        return

    process = Popen(
        [
            executable,
            str(Path(__file__).resolve()),
            "_daemon",
            mode,
        ],
        stdin=DEVNULL,
        stdout=DEVNULL,
        stderr=DEVNULL,
        start_new_session=True,
    )

    for _ in range(50):

        if get_active_pid() == process.pid:

            print(
                color(
                    "CoolerMon iniciado en modo "
                    + ("History." if mode == "history" else "normal."),
                    GREEN,
                )
            )

            return

        if process.poll() is not None:
            break

        sleep(0.1)

    print(color("Error: no se pudo iniciar CoolerMon.", RED))


def stop_monitor():
    """Detiene el proceso de monitoreo."""

    pid = get_active_pid()

    if pid is None:
        print("CoolerMon no está activo.")
        return

    kill(pid, SIGTERM)

    for _ in range(50):

        if get_active_pid() is None:
            print(color("CoolerMon detenido.", GREEN))
            return

        sleep(0.1)

    print(color("Error: no se pudo detener CoolerMon.", RED))


def main():
    """Procesa los comandos."""

    parser = ArgumentParser(
        description="Monitor de temperaturas y ventiladores."
    )

    parser.add_argument(
        "command",
        nargs="?",
        choices=("start", "status", "stop", "history"),
    )

    args = parser.parse_args(argv[1:])

    if args.command == "start":
        start_monitor("normal")

    elif args.command == "history":
        start_monitor("history")

    elif args.command == "status":
        show_status()

    elif args.command == "stop":
        stop_monitor()

    else:
        show_records()


if __name__ == "__main__":

    if len(argv) == 3 and argv[1] == "_daemon":

        if argv[2] in ("normal", "history"):
            run_monitor(argv[2])

    else:
        main()
