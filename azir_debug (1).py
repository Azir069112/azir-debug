#!/usr/bin/env python3
"""AZIR Debug – Python-Debugger und lokale Wartung für Termux."""
import argparse
import fcntl
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import pdb
import shlex
import signal
import subprocess
import sys
import tempfile
import threading
import time

APP = Path.home() / ".local" / "share" / "azir-debug"
LOG = APP / "wartung.log"
INTERVAL = 6 * 60 * 60
DEBUG_HELP = """AZIR · Python-Debugger
  n           nächste Zeile       s           in eine Funktion springen
  b 12        Halt in Zeile 12    c           bis zum nächsten Halt laufen
  p name      Wert anzeigen       pp locals() lokale Variablen anzeigen
  l .         Quelltext ansehen   w           Aufrufstapel anzeigen
  q           Debugger beenden    h           alle Befehle anzeigen
Bei einem Laufzeitfehler kannst du am Fehlerort Variablen prüfen.
Nach dem Programmende bietet pdb einen neuen Durchlauf an."""

def debug_script(script, arguments):
    path = Path(script).expanduser().absolute()
    if not path.is_file():
        raise ValueError(f"Skript nicht gefunden: {path}")
    print(DEBUG_HELP, flush=True)
    # Der Standard-Debugger übernimmt Skriptargumente, Importe und Fehleranalyse.
    os.execv(sys.executable, [sys.executable, pdb.__file__, str(path), *arguments])


def atomic_write(path, data, mode=0o600):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
        temp = Path(handle.name)
        try:
            handle.write(data)
            handle.flush()
            os.fchmod(handle.fileno(), mode)
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)


def termux_prefix():
    value = os.environ.get("PREFIX")
    if not value or not Path("/system/bin/getprop").is_file():
        raise ValueError("Für die Gerätewartung bitte Termux auf Android öffnen.")
    prefix = Path(value)
    if os.getuid() == 0 or not (prefix / "bin" / "pkg").is_file():
        raise ValueError("Die Wartung läuft als normaler Benutzer in Termux.")
    return prefix


def service_env(prefix):
    return {**os.environ, "PREFIX": str(prefix),
            "SVDIR": str(prefix / "var/service"), "LOGDIR": str(prefix / "var/log"),
            "PATH": str(prefix / "bin") + ":" + os.environ.get("PATH", "")}


def logger():
    APP.mkdir(mode=0o700, parents=True, exist_ok=True)
    log = logging.getLogger("azir")
    if not log.handlers:
        handler = RotatingFileHandler(LOG, maxBytes=256_000, backupCount=2, encoding="utf-8")
        handler.setFormatter(logging.Formatter("%(asctime)s · %(message)s"))
        log.setLevel(logging.INFO)
        log.addHandler(handler)
    return log


def usb_paths(prefix):
    result = subprocess.run([prefix / "bin/termux-usb", "-l"], capture_output=True,
                            text=True, timeout=15, check=True)
    devices = json.loads(result.stdout)
    if not isinstance(devices, list) or not all(isinstance(p, str) for p in devices):
        raise ValueError("Termux:API lieferte keine USB-Geräteliste.")
    return sorted(devices)


def maintain_usb_tools(prefix, log):
    apt = [str(prefix / "bin/apt-get"), "-o", "DPkg::Lock::Timeout=30",
           "-o", "Acquire::Retries=1", "-o", "Acquire::http::Timeout=30",
           "-o", "Acquire::https::Timeout=30"]
    env = {**service_env(prefix), "DEBIAN_FRONTEND": "noninteractive"}
    for action in (["-o", "APT::Update::Error-Mode=any", "update"],
                   ["-y", "--no-remove", "-o", "Dpkg::Options::=--force-confold",
                    "install", "termux-api"]):
        result = subprocess.run([*apt, *action], env=env, stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, errors="replace")
        if result.returncode:
            raise RuntimeError(f"APT ({result.returncode}): {result.stdout.strip()[-1400:]}")
    log.info("Termux-USB-Werkzeuge geprüft. %s", result.stdout.strip()[-450:])


def run_service(prefix):
    log = logger()
    previous = None
    state = APP / "naechste-pruefung"
    try:
        due = float(state.read_text())
        if not time.time() <= due <= time.time() + INTERVAL:
            due = 0
    except (OSError, ValueError):
        due = 0
    log.info("USB-Monitor gestartet.")
    stopping = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stopping.set())
    while not stopping.is_set():
        try:
            paths = usb_paths(prefix)
            observation = ", ".join(paths) if paths else "Kein USB-Gerät angeschlossen."
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            observation = f"USB-Abfrage fehlgeschlagen: {error}. Termux:API prüfen."
        if observation != previous:
            log.info("%s", observation)
            previous = observation
        if time.time() >= due and not stopping.is_set():
            try:
                maintain_usb_tools(prefix, log)
                delay = INTERVAL
            except (OSError, RuntimeError) as error:
                log.error("%s – neuer Versuch in 30 Minuten.", error)
                delay = 1800
            due = time.time() + delay
            atomic_write(state, str(due).encode())
        stopping.wait(60)
    log.info("USB-Monitor beendet.")


def service_dir(prefix):
    return prefix / "var/service/azir-mesh-debug"


def install_service(prefix):
    directory = service_dir(prefix)
    env = service_env(prefix)
    daemon = prefix / "bin/service-daemon"
    if not daemon.is_file():
        raise ValueError("Bitte zuerst „pkg install termux-services termux-api“ ausführen.")
    # Die USB-Abfrage prüft auch die separate Android-App vor dem Autostart.
    usb_paths(prefix)
    installed = APP / "azir_debug.py"
    atomic_write(installed, Path(__file__).read_bytes())
    shell = prefix / "bin/sh"
    run = f"#!{shell}\nexec {shlex.quote(sys.executable)} {shlex.quote(str(installed))} dienst\n"
    boot = (f"#!{shell}\nexport PREFIX={shlex.quote(str(prefix))}\n"
            'export PATH="$PREFIX/bin:$PATH" SVDIR="$PREFIX/var/service" LOGDIR="$PREFIX/var/log"\n'
            'exec "$PREFIX/bin/service-daemon" start\n')
    atomic_write(directory / "run", run.encode(), 0o700)
    atomic_write(Path.home() / ".termux/boot/start-azir-mesh-debug", boot.encode(), 0o700)
    subprocess.run([daemon, "start"], env=env, check=True, stdout=subprocess.DEVNULL)
    # runsvdir entdeckt neue Dienstordner asynchron.
    for _ in range(20):
        if (directory / "supervise/ok").exists():
            break
        time.sleep(0.5)
    (directory / "down").unlink(missing_ok=True)
    subprocess.run([prefix / "bin/sv", "-w", "10", "up", directory], env=env, check=True)
    print(f"Dienst aktiviert. Protokoll: {LOG}")



def read_varint(data, offset):
    value = 0
    for shift in range(0, 70, 7):
        if offset == len(data):
            break
        byte = data[offset]
        offset += 1
        if shift == 63 and byte > 1:
            break
        value |= (byte & 127) << shift
        if byte < 128:
            return value, offset
    raise ValueError("Unvollständige oder ungültige Protobuf-Zahl im Geräteprofil.")


def varint(value):
    out = bytearray()
    while value >= 128:
        out.append((value & 127) | 128)
        value >>= 7
    out.append(value)
    return bytes(out)


def wire_fields(data):
    """Liefert Feldnummer, Drahttyp, Nutzdaten und die ursprünglichen Bytes."""
    offset = 0
    while offset < len(data):
        start = offset
        key, offset = read_varint(data, offset)
        number, kind = divmod(key, 8)
        if not 0 < number < 2**29 or kind not in (0, 1, 2, 5):
            raise ValueError("Die Datei enthält kein unterstütztes binäres Meshtastic-Profil.")
        if kind == 2:
            size, offset = read_varint(data, offset)
            end = offset + size
        elif kind == 0:
            _, end = read_varint(data, offset)
        else:
            end = offset + (8 if kind == 1 else 4)
        if end > len(data):
            raise ValueError("Das Geräteprofil ist unvollständig.")
        yield number, kind, data[offset:end], data[start:end]
        offset = end


def submessage(fields, number):
    matches = [(kind, data) for tag, kind, data, _ in fields if tag == number]
    if len(matches) != 1 or matches[0][0] != 2:
        raise ValueError("Vollständigen aktuellen Export mit Funkkonfiguration und "
                         "Sicherheitsdaten dieses T-Deck Pro wählen.")
    return matches[0][1]


def wrap_message(number, data):
    return varint(number * 8 + 2) + varint(len(data)) + data


def debug_profile(source):
    # Meshtastic clientonly.proto: DeviceProfile.config = 4;
    # localonly.proto: LocalConfig.security = 9. Nur diesen Abschnitt exportieren.
    config = submessage(wire_fields(source), 4)
    security = list(wire_fields(submessage(wire_fields(config), 9)))
    for key_number in (1, 2):
        key = submessage(security, key_number)
        if len(key) != 32 or len(set(key)) == 1:
            raise ValueError("Der Export enthält kein vollständiges Geräteschlüsselpaar. "
                             "Aktiviere in Meshtastic unter Sicherheit die serielle Konsole "
                             "und Debug-Logs und exportiere die Konfiguration dort.")
    # SecurityConfig.serial_enabled = 5, debug_log_api_enabled = 6.
    # Andere Felder, einschließlich unbekannter neuer Optionen, bytegetreu übernehmen.
    kept = bytearray()
    for number, kind, _, raw in security:
        if number in (5, 6):
            if kind != 0:
                raise ValueError("Unbekanntes Format für die Debug-Optionen.")
        else:
            kept.extend(raw)
    kept.extend(b"\x28\x01\x30\x01")
    return wrap_message(4, wrap_message(9, kept))


def write_profile(source_path, target_path):
    source = Path(source_path).expanduser()
    target = Path(target_path).expanduser() if target_path else source.with_name("TDeck-Pro-Debug.cfg")
    with source.open("rb") as stream:
        data = stream.read(1024 * 1024 + 1)
    if len(data) > 1024 * 1024:
        raise ValueError("Datei zu groß für ein Geräteprofil.")
    contents = debug_profile(data)
    try:
        fd = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        raise ValueError(f"{target.name} existiert bereits. Mit --ausgabe einen neuen Namen wählen.") from None
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(contents)
    except BaseException:
        target.unlink(missing_ok=True)
        raise
    print(f"Importdatei für denselben T-Deck Pro: {target}")
    print("Enthält Geräteschlüssel. Privat aufbewahren. In Meshtastic über "
          "„Konfiguration importieren“ öffnen.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    profile = commands.add_parser("profil", help="Debug-Profil aus aktuellem T-Deck-Pro-Export erzeugen")
    profile.add_argument("export", help="binäre .cfg dieses Funkgeräts")
    profile.add_argument("--ausgabe", help="neue .cfg-Datei, standardmäßig neben dem Export")
    dbg = commands.add_parser("debug", help="Python-Skript interaktiv untersuchen")
    dbg.add_argument("skript")
    dbg.add_argument("argumente", nargs=argparse.REMAINDER)
    for name, description in {
        "einrichten": "USB-Monitor und Paketwartung installieren und starten",
        "status": "Dienststatus und letzte Meldungen lesen",
        "stopp": "Dienst auch für kommende Neustarts deaktivieren",
        "usb": "aktuell sichtbare USB-Geräte auflisten",
        "dienst": "Wartungsschleife im Vordergrund ausführen",
    }.items():
        commands.add_parser(name, help=description)
    args = parser.parse_args()
    if args.command == "profil":
        write_profile(args.export, args.ausgabe)
        return 0
    if args.command == "debug":
        debug_script(args.skript, args.argumente)
    prefix = termux_prefix()
    if args.command == "usb":
        print("\n".join(usb_paths(prefix)) or "Kein USB-Gerät angeschlossen.")
        return 0
    if args.command == "einrichten":
        install_service(prefix)
        return 0
    if args.command == "dienst":
        APP.mkdir(parents=True, mode=0o700, exist_ok=True)
        with (APP / "dienst.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise ValueError("Eine Wartungsschleife läuft bereits.") from None
            run_service(prefix)
        return 0
    directory = service_dir(prefix)
    if not (directory / "run").is_file():
        raise ValueError("Der Dienst ist noch nicht eingerichtet.")
    env = service_env(prefix)
    sv = prefix / "bin/sv"
    if args.command == "stopp":
        (directory / "down").touch()
        subprocess.run([sv, "d", directory], env=env, check=True)
        print("Autostart deaktiviert. Der Dienst beendet eine laufende Paketaktion und stoppt.")
        return 0
    result = subprocess.run([sv, "status", directory], env=env)
    if LOG.exists():
        print("\n".join(LOG.read_text(encoding="utf-8").splitlines()[-12:]))
    return result.returncode


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        sys.exit(f"AZIR: {exc}")
    except KeyboardInterrupt:
        sys.exit(130)
