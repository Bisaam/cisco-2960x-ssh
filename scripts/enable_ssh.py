#!/usr/bin/env python3
"""Enable SSH on a Cisco Catalyst 2960X over its USB console cable.

The script talks to the switch the way a person would in PuTTY: it types a
command, waits until the switch shows its prompt again, reads the answer, and
only then types the next command.

Passwords come from environment variables or from a file you fill in yourself.
They are never printed, logged, or accepted on the command line.
"""
from __future__ import annotations

import argparse
import datetime
import ipaddress
import os
import re
import sys
import time
import traceback
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

WORK_DIR = Path.home() / "cisco-2960x-ssh"
PASSWORD_FILE = WORK_DIR / "passwords.env"
BACKUP_DIR = WORK_DIR / "backups"

ENABLE_VAR = "SWITCH_ENABLE_PASSWORD"
SSH_VAR = "SWITCH_SSH_PASSWORD"
CONSOLE_VAR = "SWITCH_CONSOLE_PASSWORD"  # optional

DEFAULT_IP = "192.168.10.1"
DEFAULT_MASK = "255.255.255.0"
HIDDEN = "********"

PASSWORD_TEMPLATE = f"""\
# Passwords for the cisco-2960x-ssh skill. Only you should open this file.
# Type each password straight after the = sign, with no quotes and no spaces.
# Up to 25 characters: letters, digits and symbols, but not a question mark
# (the switch treats ? as a request for help).

# Protects the switch's admin mode ("enable" mode):
{ENABLE_VAR}=

# The password you will type when you log in with SSH:
{SSH_VAR}=

# Leave empty unless the console cable itself asks for a password:
{CONSOLE_VAR}=
"""

# USB chips commonly found inside console cables, by USB vendor number.
CABLE_CHIPS = {0x0403: "FTDI", 0x1A86: "CH340", 0x067B: "Prolific", 0x10C4: "CP210x"}


# ---------------------------------------------------------------- messages

class Stop(Exception):
    """A problem explained in plain words. The script stops when it sees one."""


class Cancelled(Exception):
    """The person said no."""


_secrets: set[str] = set()


def redact(text: str) -> str:
    for secret in sorted(_secrets, key=len, reverse=True):
        text = text.replace(secret, HIDDEN)
    return text


def say(text: str = "") -> None:
    """The only place this script prints. Passwords are masked here."""
    print(redact(text), flush=True)


def step(number: int, title: str, why: str) -> None:
    say(f"\n[{number}/8] {title}")
    say(f"      {why}")


def ask_yes(ask, question: str) -> bool:
    while True:
        answer = ask(f"{question} (yes/no): ").strip().lower()
        if answer in ("yes", "y"):
            return True
        if answer in ("no", "n", ""):
            return False
        say("Please type yes or no.")


# ---------------------------------------------------------------- settings

@dataclass
class Settings:
    hostname: str
    domain: str
    username: str
    ip: str
    mask: str


@dataclass
class Passwords:
    enable: str = field(repr=False)
    ssh: str = field(repr=False)
    console: str = field(repr=False, default="")


def check_hostname(value: str) -> str:
    if not re.fullmatch(r"[A-Za-z](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", value):
        raise ValueError("Hostname: start with a letter, then letters, digits or "
                         "hyphens, no spaces (example: SW1).")
    return value


def check_domain(value: str) -> str:
    label = r"[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?"
    if not re.fullmatch(rf"{label}(?:\.{label})*", value):
        raise ValueError("Domain name: letters, digits, hyphens and dots only "
                         "(example: lab.local).")
    return value


def check_username(value: str) -> str:
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_.-]{0,31}", value):
        raise ValueError("Username: start with a letter, then letters, digits, dot, "
                         "hyphen or underscore, no spaces (example: admin).")
    return value


def check_ip(value: str) -> str:
    try:
        address = ipaddress.IPv4Address(value)
    except ValueError:
        raise ValueError("IP address: four numbers with dots, such as 192.168.10.1.") from None
    if (address.is_multicast or address.is_loopback or address.is_unspecified
            or address.is_link_local or address.is_reserved):
        raise ValueError("That IP address is reserved. Use one such as 192.168.10.1.")
    return str(address)


def check_mask(value: str) -> str:
    try:
        network = ipaddress.IPv4Network(f"0.0.0.0/{value}")
        # The second test rejects "0.0.0.255", which Python reads as a wildcard mask.
        good = str(network.netmask) == value and 1 <= network.prefixlen <= 30
    except ValueError:
        good = False
    if not good:
        raise ValueError("Mask: something like 255.255.255.0.")
    return value


def check_ip_in_subnet(ip: str, mask: str) -> None:
    network = ipaddress.IPv4Interface(f"{ip}/{mask}").network
    if ipaddress.IPv4Address(ip) in (network.network_address, network.broadcast_address):
        raise ValueError(f"{ip} is the first or last address of its subnet, so a device "
                         "can't use it. Pick one in between.")


def laptop_address(ip: str, mask: str) -> str:
    network = ipaddress.IPv4Interface(f"{ip}/{mask}").network
    return next(str(host) for host in network.hosts() if str(host) != ip)


# ---------------------------------------------------------------- passwords

def read_password_file(path: Path) -> dict[str, str]:
    if not path.exists():
        return {}
    raw = path.read_bytes()
    # Notepad and PowerShell can save text in different formats.
    encoding = "utf-16" if raw[:2] in (b"\xff\xfe", b"\xfe\xff") else "utf-8-sig"
    try:
        text = raw.decode(encoding)
    except UnicodeDecodeError:
        raise Stop(f"I can't read {path}. Save it again in Notepad with encoding UTF-8.") from None
    values = {}
    for line in text.splitlines():
        if line.strip() and not line.lstrip().startswith("#") and "=" in line:
            name, value = line.split("=", 1)
            values[name.strip()] = value.strip()
    return values


def password_problem(value: str) -> str | None:
    """Say what is wrong with a password without repeating the password."""
    if not value:
        return "is empty"
    if len(value) > 1 and value[0] == value[-1] and value[0] in "\"'":
        return "has quote marks around it; remove them"
    if "?" in value:
        return "contains a question mark, which the switch treats as a help request"
    if any(not 33 <= ord(ch) <= 126 for ch in value):
        return "contains a space or a character that isn't on a plain English keyboard"
    if len(value) > 25:
        return "is longer than 25 characters, the most the switch accepts"
    return None


def load_passwords(path: Path, required: bool = True) -> Passwords:
    from_file = read_password_file(path)
    found, problems = {}, []
    for name in (ENABLE_VAR, SSH_VAR, CONSOLE_VAR):
        value = os.environ.get(name) or from_file.get(name, "")
        if value:
            _secrets.add(value)
        problem = password_problem(value)
        if problem and (value or (required and name != CONSOLE_VAR)):
            problems.append(f"  - {name} {problem}")
        found[name] = value
    if problems:
        if not path.exists():
            problems.append("  (There is no password file yet. Create it with --make-password-file.)")
        raise Stop("The passwords aren't ready yet:\n" + "\n".join(problems)
                   + f"\nFill them in here, save, and run this again:\n  {path}")
    if required and min(len(found[ENABLE_VAR]), len(found[SSH_VAR])) < 8:
        say("Note: at least one password is shorter than 8 characters. It will work, "
            "but a longer one is safer.")
    return Passwords(found[ENABLE_VAR], found[SSH_VAR], found[CONSOLE_VAR])


def check_not_a_name(passwords: Passwords, s: Settings, path: Path, ask=None) -> None:
    """Warn about a password that can be read off the switch's own names.

    It would be the first guess of anyone trying to get in. The person can accept that.
    With nobody to ask (a dry run), it only reports the problem.
    """
    names = " ".join((s.hostname, s.domain, s.username)).lower()
    bad = {variable: value for variable, value in ((ENABLE_VAR, passwords.enable), (SSH_VAR, passwords.ssh))
           if value.lower() in names}
    if not bad:
        return
    warning = ("Easy to guess: the password in " + " and in ".join(bad) + " is the same as, or part of, "
               f"the hostname, domain name or username.\nTo change it, edit and save this file:\n  {path}")
    if ask is None:
        raise Stop(warning)
    say(f"\nWARNING. {warning}")
    if not ask_yes(ask, "Use it anyway?"):
        raise Cancelled("Nothing was changed. Save a different password, then run this again.")
    # Masking these would blank out the names too, and make the list of changes unreadable.
    # The commands that carry a password still show ******** in its place.
    _secrets.difference_update(bad.values())


def make_password_file(path: Path) -> None:
    if path.exists():
        say(f"The password file already exists, so I left it alone:\n  {path}")
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(PASSWORD_TEMPLATE, encoding="utf-8")
        say(f"Created an empty password file:\n  {path}")
    say(f'Open it, fill it in and save it:\n  notepad "{path}"')


# ---------------------------------------------------------------- serial port

def detected_ports() -> list:
    from serial.tools import list_ports
    return sorted(list_ports.comports())


def describe_port(port) -> str:
    chip = CABLE_CHIPS.get(port.vid)
    hint = f"   <- looks like a console cable ({chip} chip)" if chip else ""
    return f"{port.device}: {port.description}{hint}"


def show_ports() -> list:
    ports = detected_ports()
    if ports:
        say("COM ports found:")
        for port in ports:
            say(f"  {describe_port(port)}")
    else:
        say("No COM ports found. Plug in the USB console cable. If it is plugged in, look in "
            "Device Manager for a device with a yellow warning sign: it needs a driver.")
    return ports


def open_serial(name: str):
    import serial
    try:
        # 9600 baud, 8 data bits, no parity, 1 stop bit, no flow control.
        return serial.serial_for_url(
            name, baudrate=9600, bytesize=serial.EIGHTBITS, parity=serial.PARITY_NONE,
            stopbits=serial.STOPBITS_ONE, xonxoff=False, rtscts=False, dsrdtr=False,
            timeout=0.1, write_timeout=10)
    except (serial.SerialException, ValueError) as error:
        if "PermissionError" in str(error) or "denied" in str(error).lower():
            raise Stop(f"{name} is in use by another program. Close PuTTY or any other "
                       "terminal window that has it open, then try again.") from None
        raise Stop(f"I couldn't open {name}. Unplug the cable, plug it back in, and check "
                   f"the port number with --list-ports.\n  Details: {error}") from None


# ---------------------------------------------------------------- reading the switch

# A switch log message, for example:
#   *Mar  1 00:12:01.123: %LINK-3-UPDOWN: Interface Vlan1, changed state to up
# These can appear at any moment, even in the middle of something else.
LOG_RE = re.compile(
    r"(?:\d{1,10}: )?"
    r"(?:[*.]?[A-Z][a-z]{2}\s+\d{1,2}(?:\s+\d{4})?\s+\d{1,2}:\d{2}:\d{2}(?:\.\d+)?"
    r"(?:\s+[A-Za-z]{2,5})?:\s+|(?:\d+[ywdh])+: |\d+:\d{2}:\d{2}: )?"
    r"%[A-Z][A-Z0-9_]*(?:-[A-Z0-9_]+)*-[0-7]-[A-Z0-9_]+:[^\r\n]*")

PROMPT_RE = re.compile(r"(?P<host>[A-Za-z0-9][\w.-]*)(?:\((?P<mode>[^()\s]+)\))?(?P<end>[>#])")

QUESTION_RE = re.compile(r"(\[yes/no\]:?|\[confirm\]|\]\s*\?|\?\s*\[[^\]]*\]:?)$", re.I)

# Checked in this order against the last line on screen.
STATES = [
    ("dialog", re.compile(r"enter the initial configuration dialog\?", re.I)),
    ("autoinstall", re.compile(r"terminate autoinstall\?", re.I)),
    ("press_return", re.compile(r"Press RETURN to get started", re.I)),
    ("setup_secret", re.compile(r"^(Enter|Confirm) enable secret.*:$", re.I)),
    ("setup_menu", re.compile(r"^Enter your selection\s*\[\d\]:$", re.I)),
    ("setup", re.compile(r"enter basic management setup\?|^Enter host ?name \[", re.I)),
    ("username", re.compile(r"^(Username|login):$", re.I)),
    ("password", re.compile(r"^Password:$", re.I)),
    ("more", re.compile(r"--More--")),
    ("bootloader", re.compile(r"^switch:$")),
    ("question", QUESTION_RE),
]

# Lines that start with % but are only information.
NOTICE_RE = re.compile(
    r"%\s*(Generating \d+ bit RSA|The key modulus size|You already have RSA keys"
    r"|They will be replaced|Do you really want to replace|Key pair was generated"
    r"|Please answer 'yes' or 'no'|Warning)", re.I)
CLI_ERROR_RE = re.compile(
    r"%\s*(Invalid|Incomplete|Ambiguous|Unrecognized|Unknown|Bad|Error|Authorization|Access)", re.I)

# A safety net: these must never reach the switch, whatever else goes wrong.
FORBIDDEN_RE = re.compile(r"\s*(do\s+)?(erase|delete|format|reload|squeeze|wr\w*\s+e)", re.I)


# Ctrl+U before Enter clears anything half-typed, and cancels a waiting "[confirm]" question.
# Without it, Enter could run a command, even a reload, that someone left on the screen.
SAFE_ENTER = "\x15\r"


def clean(raw: str) -> str:
    """Remove control characters and log messages from what the switch sent."""
    text = raw.replace("\x00", "").replace("\x07", "")
    text = re.sub(r"\r+\n", "\n", text)
    text = re.sub(r"\x08+ *\x08*|\r +\r", "", text)
    return LOG_RE.sub("", text.replace("\r", "\n"))


def last_line(text: str) -> str:
    return next((ln.strip() for ln in reversed(text.split("\n")) if ln.strip()), "")


def without_blank_lines(text: str) -> str:
    """Log messages leave blank lines behind, which would split up a block of settings."""
    return re.sub(r"\n\s*\n", "\n", text)


def squash(text: str) -> str:
    return re.sub(r"\s+", "", text)


def classify(line: str) -> str | None:
    if PROMPT_RE.fullmatch(line):
        return "prompt"
    return next((name for name, pattern in STATES if pattern.search(line)), None)


def find_errors(output: str, strict: bool) -> list[str]:
    """Return the real error lines.

    strict (used for configuration commands): any "%" line that isn't a known
    notice counts. Otherwise (used for "show" commands): only known error words.
    """
    errors = []
    for line in map(str.strip, output.split("\n")):
        if line.startswith("ERROR:"):
            errors.append(line)
        elif line.startswith("%") and not NOTICE_RE.match(line):
            if strict or CLI_ERROR_RE.match(line):
                errors.append(line)
    return errors


class Console:
    """A conversation with the switch over the serial port."""

    SETTLE = 0.3          # a prompt counts once nothing has followed it for this long
    QUICK_ENTERS = 6      # an idle console often needs a few Enters to wake up...
    QUICK_EVERY = 1       # ...so the first ones follow each other after a second of silence
    POKE_EVERY = 5        # after those, press Enter again after this many silent seconds
    SILENCE_LIMIT = 180   # give up if the switch never sends a single character

    def __init__(self, port, clock=time.monotonic):
        self.port, self.clock = port, clock
        self.buf = ""
        self.hosts: set[str] = set()
        self.bytes_seen = self.bad_bytes = 0

    # -- basic reading and writing

    def _pump(self) -> bool:
        data = self.port.read(max(1, self.port.in_waiting))
        if not data:
            return False
        self.bytes_seen += len(data)
        self.bad_bytes += sum(b > 126 or (b < 32 and b not in b"\r\n\t\b\a\0\x1b") for b in data)
        self.buf += data.decode("ascii", "replace")
        return True

    def _write(self, text: str) -> None:
        self.port.write(text.encode("ascii"))
        self.port.flush()

    def _send(self, text: str) -> None:
        """Forget old output, then send. Used for answers to questions."""
        self._until_quiet(0.1)
        self.buf = ""
        self._write(text)

    def _until_quiet(self, seconds: float, limit: float = 10) -> None:
        start = last = self.clock()
        while self.clock() - last < seconds and self.clock() - start < limit:
            if self._pump():
                last = self.clock()

    def _type(self, text: str) -> None:
        """Type a command, without Enter, and check the switch received every letter.

        The switch repeats back what it receives. Comparing the two means a letter
        lost on the cable can't turn into a wrong command or a wrong password.
        """
        if FORBIDDEN_RE.match(text):
            raise Stop("Safety stop: this script never erases, deletes or reloads.")
        longest_host = max(map(len, self.hosts), default=0)
        for _ in range(2):
            self._send(text)
            if longest_host + len("(config-line)#") + len(text) > 77:
                # Long lines scroll sideways on the switch, so they can't be compared.
                self._until_quiet(0.5)
                return
            start = self.clock()
            while self.clock() - start < 5:
                self._pump()
                if squash(clean(self.buf)).endswith(squash(text)):
                    return
            self._write("\x15")  # Ctrl+U clears the half-typed line
            self._until_quiet(0.5)
        raise Stop("The switch isn't repeating back what I type correctly, so I stopped "
                   "before pressing Enter. Check that the cable is firmly plugged in.")

    def _wait(self, test, idle: float, total: float):
        """Read until test(last line) gives an answer and the output has settled."""
        start = last = self.clock()
        nudged = False
        while True:
            if self._pump():
                last = self.clock()
            quiet = self.clock() - last
            if quiet >= self.SETTLE:
                hit = test(last_line(clean(self.buf)))
                if hit:
                    return hit
                if quiet >= 5 and not nudged and self._prompt_is_buried():
                    nudged = True  # something was printed after the prompt; ask for a new one
                    self._write("\r")
                    last = self.clock()
            if quiet >= idle or self.clock() - start >= total:
                return None

    def _known_prompt(self, line: str):
        match = PROMPT_RE.fullmatch(line)
        # The switch may shorten a long hostname in its prompt.
        if match and any(host == match["host"] or
                         (len(match["host"]) >= 10 and host.startswith(match["host"]))
                         for host in self.hosts):
            return match
        return None

    def _prompt_is_buried(self) -> bool:
        return any(self._known_prompt(line.strip()) for line in clean(self.buf).split("\n"))

    # -- getting from any state to the admin (#) prompt

    def to_privileged(self, username: str, passwords: Passwords, ask, boot_timeout: float) -> None:
        start = quiet_since = self.clock()
        next_note = start + 15
        seen: Counter = Counter()
        username_sent = login_sent = console_sent = False
        enters = 1
        received = ""  # the last thing the switch showed, for messages

        self._until_quiet(1.0)
        self._send(SAFE_ENTER)
        quiet_since = self.clock()

        while True:
            if self._pump():
                quiet_since = self.clock()
            now = self.clock()
            state = None
            if now - quiet_since >= self.SETTLE:
                line = last_line(clean(self.buf))
                received = line or received
                state = classify(line)

            if state is None:
                if self.bytes_seen >= 8 and self.bad_bytes / self.bytes_seen > 0.3:
                    raise Stop("The switch is sending unreadable characters. The console speed is "
                               "probably not 9600, or this COM port isn't the switch.")
                if not self.bytes_seen and now - start > self.SILENCE_LIMIT:
                    raise Stop("The switch sent nothing at all. Check that it has power, that the "
                               "cable is in the port marked CONSOLE (not an Ethernet port), and "
                               "that the COM port is right. If the SYST light is still blinking, "
                               "the switch is starting up: wait and run this again.")
                if now - start > boot_timeout:
                    raise Stop(f"The switch still isn't ready after {boot_timeout / 60:.0f} minutes. "
                               f"The last thing it showed was:\n  {received}")
                if now >= next_note:
                    if self.bytes_seen:
                        say(f"      Still waiting, {now - start:.0f} seconds so far. A switch that is "
                            "starting up can take minutes. The last thing it showed:")
                        say(f"        {received[:70] or '(blank lines)'}")
                    else:
                        say(f"      Still waiting, {now - start:.0f} seconds so far. Nothing has "
                            "arrived from the switch yet.")
                    next_note = now + 30
                if now - quiet_since >= (self.QUICK_EVERY if enters < self.QUICK_ENTERS
                                         else self.POKE_EVERY):
                    self._send("\r")
                    enters += 1
                    quiet_since = self.clock()
                continue

            seen[state] += 1
            if seen[state] > 8:
                raise Stop(f"The switch keeps showing the same thing, so I stopped:\n  {line}")

            if state == "dialog":
                say("      It offers the setup wizard. Answering no: we do the setup ourselves.")
                self._send("no\r")
            elif state == "autoinstall":
                say("      It offers to stop autoinstall. Answering yes.")
                self._send("yes\r")
            elif state == "press_return":
                say("      It says 'Press RETURN to get started'. Pressing Enter.")
                self._send("\r")
            elif state == "setup_secret":
                if ask is None:
                    raise Stop("This software version wants an admin password before it lets anyone "
                               "in, so a read-only check can't go further. Do a real run instead.")
                if line.lower().startswith("enter"):
                    say("      This software version wants an admin password before it lets anyone in.")
                    if not ask_yes(ask, "Send it the enable password you prepared?"):
                        raise Cancelled("The switch won't continue without that password.")
                self._send(passwords.enable + "\r")
            elif state == "setup_menu":
                self._send("0\r")  # 0 = go to the command prompt without saving
            elif state in ("setup", "question"):
                say("      It was left in the middle of a question. Cancelling that with Ctrl+C.")
                self._send("\x03")
            elif state == "more":
                self._send("q")
            elif state == "bootloader":
                raise Stop("The switch is at its 'switch:' recovery prompt, which means it didn't "
                           "load its software. That has to be fixed before SSH can be set up.")
            elif state == "username":
                if username_sent:
                    raise Stop("The switch refused the username and password. Check the username "
                               f"and {SSH_VAR}.")
                if not username or not passwords.ssh:
                    raise Stop("The switch asks for a username and password. Give --username, and "
                               f"put the password in {SSH_VAR}.")
                say("      It asks for a login. Sending the SSH username and password.")
                username_sent = True
                self._send(username + "\r")
            elif state == "password":
                if username_sent and not login_sent:
                    login_sent = True
                    self._send(passwords.ssh + "\r")
                elif passwords.console and not console_sent:
                    say("      It asks for the console password. Sending it.")
                    console_sent = True
                    self._send(passwords.console + "\r")
                elif seen["password"] <= 4 and not console_sent and not login_sent:
                    self._send("\r")  # perhaps a leftover question; empty answers end it
                else:
                    raise Stop("The console cable asks for a password I don't have, or the one "
                               f"given is wrong. Put the right one in {CONSOLE_VAR}.")
            elif state == "prompt":
                match = PROMPT_RE.fullmatch(line)
                self.hosts.add(match["host"])
                if match["mode"]:
                    say("      It was left in configuration mode. Leaving that with 'end'.")
                    self._send("end\r")
                elif match["end"] == "#":
                    return
                else:
                    self._enable(passwords)
                    return
            quiet_since = self.clock()

    def _enable(self, passwords: Passwords) -> None:
        def test(line):
            match = self._known_prompt(line)
            return match["end"] if match else "password" if classify(line) == "password" else None

        self._type("enable")
        self._send("\r")
        hit = self._wait(test, 15, 30)
        if hit == "password":
            if passwords.enable:
                self._send(passwords.enable + "\r")
                hit = self._wait(test, 15, 30)
            if hit == "password":
                for _ in range(3):  # empty answers bring the > prompt back
                    self._send("\r")
                    if self._wait(test, 15, 30) != "password":
                        break
                raise Stop("The switch already has an enable password, and "
                           f"{ENABLE_VAR} is empty or different. Put the switch's current one there and try again.")
        if hit != "#":
            raise Stop("I couldn't get into the switch's admin mode ('enable').")

    # -- running one command

    def command(self, text: str, mode: str = "", shown: str | None = None, strict: bool = False,
                idle: float = 30, total: float = 300, answers=()) -> str:
        """Run one command, wait for the prompt, and return the output."""
        secret = shown is not None
        shown = shown or text

        def test(line):
            match = self._known_prompt(line)
            if match:
                return ("prompt", match)
            for pattern, reply in answers:
                if pattern.search(line):
                    return ("answer", reply)
            return ("question", line) if QUESTION_RE.search(line) else None

        self._type(text)
        self._send("\r")
        output = ""
        while True:
            hit = self._wait(test, idle, total)
            if hit is None:
                tail = "" if secret else f"\nLast line received:\n  {last_line(clean(self.buf))}"
                raise Stop(f"The switch didn't show its prompt again after this command:\n"
                           f"  {shown}{tail}")
            kind, value = hit
            output += clean(self.buf)
            if kind == "prompt":
                break
            if kind == "question":
                self._send("\x03")
                raise Stop(f"The switch asked something I didn't expect after this command:\n"
                           f"  {shown}\nIt asked:\n  {value}")
            self._send(value() + "\r")

        errors = find_errors(output, strict)
        if errors:
            raise Stop(f"The switch rejected this command:\n  {shown}\nIt answered:\n  "
                       + "\n  ".join(errors))
        if (value["mode"] or "") != mode or value["end"] != "#":
            raise Stop(f"After this command the switch showed an unexpected prompt "
                       f"({value[0]}):\n  {shown}")
        lines = output.strip("\n").split("\n")
        while lines and (not lines[-1].strip() or self._known_prompt(lines[-1].strip())):
            lines.pop()
        return "\n".join(lines)

    def leave_config_mode(self) -> None:
        """After a problem, try to leave the switch at its normal # prompt."""
        try:
            self._send("\x03")
            self._until_quiet(1.0)
            self._send(SAFE_ENTER)
            match = self._wait(self._known_prompt, 5, 10)
            if match and match["mode"]:
                self._send("end\r")
                self._wait(self._known_prompt, 5, 10)
        except Exception:
            pass  # the original problem is the one worth reporting


# ---------------------------------------------------------------- the commands

READ_COMMANDS = ["terminal length 0", "show version", "show running-config",
                 "show ip interface brief", "show crypto key mypubkey rsa"]
VERIFY_COMMANDS = ["show ip ssh", "show ip interface brief",
                   "show running-config | section line vty"]
SAVE_COMMAND = "copy running-config startup-config"


@dataclass
class Cmd:
    text: str = field(repr=False)   # what is really sent
    mode: str                       # the mode the prompt must show afterwards
    shown: str | None = None        # what to print instead, when text holds a password

    @property
    def label(self) -> str:
        return self.shown or self.text


def config_commands(s: Settings, passwords: Passwords | None, new_key: bool, set_ip: bool) -> list[Cmd]:
    enable = passwords.enable if passwords else HIDDEN
    ssh = passwords.ssh if passwords else HIDDEN
    user = f"username {s.username} privilege 15 secret"
    commands = [
        Cmd("configure terminal", "config"),
        Cmd(f"hostname {s.hostname}", "config"),
        Cmd(f"enable secret {enable}", "config", f"enable secret {HIDDEN}"),
        Cmd(f"ip domain-name {s.domain}", "config"),
    ]
    if new_key:
        commands.append(Cmd("crypto key generate rsa modulus 2048", "config"))
    commands += [
        Cmd("ip ssh version 2", "config"),
        Cmd(f"{user} {ssh}", "config", f"{user} {HIDDEN}"),
        Cmd("line vty 0 15", "config-line"),
        Cmd("login local", "config-line"),
        Cmd("transport input ssh", "config-line"),
        Cmd("interface vlan 1", "config-if"),
    ]
    if set_ip:
        commands.append(Cmd(f"ip address {s.ip} {s.mask}", "config-if"))
    return commands + [Cmd("no shutdown", "config-if"), Cmd("end", "")]


def print_commands(commands: list[Cmd]) -> None:
    for cmd in commands:
        inner = cmd.mode in ("config-line", "config-if") and not re.match("line |interface ", cmd.text)
        say("        " + ("  " if inner else "") + cmd.label)


# ---------------------------------------------------------------- understanding the output

def image_info(show_version: str) -> tuple[str, str, bool]:
    """Return (image name, model, has k9)."""
    file = re.search(r'System image file is "([^"]+)"', show_version)
    software = re.search(r"Software \(([^)]+)\)", show_version)
    names = [m[1] for m in (file, software) if m]
    model = re.search(r"\bWS-C\w+(?:-\w+)*", show_version)
    if not names:
        raise Stop("I couldn't find the software image name in 'show version'.")
    return names[0], model[0] if model else "unknown", any("k9" in n.lower() for n in names)


@dataclass
class Current:
    hostname: str
    domain: str
    vlan1_ip: str      # "" when there is none
    vlan1_mask: str    # "" when there is none or it came from DHCP
    keys: list[str]    # RSA keys other than the web server's own


def read_current(running: str, brief: str, keys: str) -> Current:
    running = without_blank_lines(running)

    def first(pattern):
        match = re.search(pattern, running, re.M)
        return match[1] if match else ""

    vlan = re.search(r"^interface Vlan1[ \t]*\n((?:[ \t]+.*\n?)*)", running, re.M)
    address = re.search(r"^\s+ip address (\d\S+) (\d\S+)\s*$", vlan[1], re.M) if vlan else None
    row = vlan1_row(brief)
    ip = address[1] if address else row["ip"] if row and row["ip"][0].isdigit() else ""
    names = re.findall(r"^\s*Key name:\s*(\S+)", keys, re.M)
    # The switch makes "TP-self-signed" keys by itself for its built-in web page.
    names = [n for n in names if not n.startswith("TP-self-signed") and not n.endswith(".server")]
    return Current(first(r"^hostname (\S+)"), first(r"^ip domain[- ]name (\S+)"),
                   ip, address[2] if address else "", names)


def vlan1_row(brief: str):
    return re.search(r"^Vlan1\s+(?P<ip>\S+)\s+\S+\s+\S+\s+(?P<status>administratively down|\S+)"
                     r"\s+(?P<protocol>\S+)", brief, re.M)


def check_no_blockers(running: str, username: str) -> None:
    """Find settings that would make the commands fail halfway, before changing anything."""
    if re.search(r"^aaa new-model", running, re.M):
        raise Stop("This switch uses 'aaa new-model', a different login system in which "
                   "'login local' doesn't work. I changed nothing. Ask whoever set it up.")
    if username and re.search(rf"^username {re.escape(username)}\b.* password ", running, re.M):
        raise Stop(f"The user '{username}' already exists with an older kind of password, and the "
                   "switch refuses to have both kinds. I changed nothing. Choose another username.")


def verify_ssh(output: str) -> str | None:
    if re.search(r"SSH Enabled - version 2\.0", output):
        return None
    return "SSH version 2 isn't enabled."


def verify_ip(output: str, ip: str) -> str | None:
    row = vlan1_row(output)
    if not row:
        return "Vlan1 isn't in the interface list."
    if row["ip"] != ip:
        return f"Vlan1 has the address {row['ip']} instead of {ip}."
    if row["status"].startswith("admin"):
        return "Vlan1 is still switched off."
    return None


def verify_vty(output: str) -> str | None:
    output = without_blank_lines(output)
    covered = set()
    for block in re.finditer(r"^line vty (\d+)(?: (\d+))?[ \t]*\n((?:[ \t]+.*(?:\n|$))*)", output, re.M):
        lines = [ln.strip() for ln in block[3].split("\n")]
        if "login local" in lines and "transport input ssh" in lines:
            covered.update(range(int(block[1]), int(block[2] or block[1]) + 1))
    missing = sorted(set(range(16)) - covered)
    if missing:
        return f"These remote login lines aren't set to SSH with a username: {missing}."
    return None


# ---------------------------------------------------------------- the whole job

def dry_run(s: Settings, port_name: str, password_file: Path) -> None:
    say("DRY RUN: nothing is sent, and the COM port isn't opened.")
    say(f"Port: {port_name or '(not chosen yet)'}, 9600 baud, 8 data bits, no parity, 1 stop bit, "
        "no flow control")
    try:
        check_not_a_name(load_passwords(password_file), s, password_file)
        say("Passwords: found, and the switch will accept their format.")
    except Stop as problem:
        say(f"Passwords: need attention (fine for a dry run).\n{problem}")
    _secrets.clear()  # nothing below contains a password, so nothing needs masking
    say("\nFirst, commands that only read:")
    say("        enable")
    for text in READ_COMMANDS:
        say(f"        {text}")
    say("\nThen, only after you type yes, the changes:")
    print_commands(config_commands(s, None, True, True))
    say("\nThen the checks:")
    for text in VERIFY_COMMANDS:
        say(f"        {text}")
    say("\nAnd only if every check passes, the save:")
    say(f"        {SAVE_COMMAND}")
    say("\nIf the switch already has RSA keys or another IP address, a real run asks you before "
        "replacing them.")


def save_backup(running: str, folder: Path, hostname: str) -> Path:
    start = running.find("\nversion ")
    if start < 0 or last_line(running) != "end":
        raise Stop("The configuration I read looks incomplete, so I don't have a good backup. "
                   "I changed nothing. Run this again.")
    folder.mkdir(parents=True, exist_ok=True)
    safe_name = re.sub(r"[^\w.-]", "_", hostname or "switch")
    path = folder / f"{safe_name}-{datetime.datetime.now():%Y%m%d-%H%M%S}.cfg"
    path.write_text(running[start + 1:].rstrip() + "\n", encoding="utf-8")
    return path


def verify_all(con: Console, ip: str) -> list[str]:
    checks = [verify_ssh, lambda out: verify_ip(out, ip), verify_vty]
    problems = []
    for text, check in zip(VERIFY_COMMANDS, checks):
        for _ in range(3):  # a log message can land inside the output, so look again
            problem = check(con.command(text))
            if problem is None:
                break
        say(f"      {'FAILED' if problem else 'OK    '} {text}")
        if problem:
            problems.append(problem)
    return problems


def look(con: Console, username: str, passwords: Passwords, ask, backup_dir: Path,
         boot_timeout: float) -> Current:
    """Steps 1 to 4, which only read. ask is None when there is nobody to ask."""
    step(1, "Finding out what the switch is doing",
         "I press Enter and look at what comes back.")
    step(2, "Entering admin mode",
         "'enable' unlocks all commands. 'terminal length 0' stops the switch pausing on long output.")
    con.to_privileged(username, passwords, ask, boot_timeout)
    con.command("terminal length 0")
    say("      Ready.")

    step(3, "Checking the software",
         "SSH needs encryption. Only software with 'k9' in its name includes it.")
    image, model, has_k9 = image_info(con.command("show version"))
    say(f"      Model: {model}\n      Software: {image}")
    if not has_k9:
        raise Stop(f"This software has no 'k9' in its name, so it can't do SSH:\n  {image}\n"
                   "I changed nothing. The switch needs a k9 software image first.")
    if not model.startswith("WS-C2960X"):
        if ask is None:
            say("      Note: this doesn't look like a 2960X.")
        elif not ask_yes(ask, "This doesn't look like a 2960X. Continue anyway?"):
            raise Cancelled("Nothing was changed.")

    step(4, "Saving a backup",
         "A copy of today's settings on your PC, in case you want to compare later.")
    running = con.command("show running-config")
    now = read_current(running, con.command("show ip interface brief"),
                       con.command("show crypto key mypubkey rsa"))
    path = save_backup(running, backup_dir, now.hostname)
    say(f"      Saved to {path}\n      Keep it private: it can contain scrambled passwords.")
    check_no_blockers(running, username)
    return now


def check_only(con: Console, username: str, passwords: Passwords, backup_dir: Path,
               boot_timeout: float) -> None:
    now = look(con, username, passwords, None, backup_dir, boot_timeout)
    say(f"\nCHECK PASSED. I only read from the switch and changed nothing.\n"
        f"  Hostname:  {now.hostname or '(none)'}\n"
        f"  Domain:    {now.domain or '(none)'}\n"
        f"  Vlan1 IP:  {now.vlan1_ip or '(none)'}\n"
        f"  RSA keys:  {', '.join(now.keys) or '(none)'}")


def configure(con: Console, s: Settings, passwords: Passwords, ask, backup_dir: Path,
              boot_timeout: float) -> None:
    now = look(con, s.username, passwords, ask, backup_dir, boot_timeout)

    step(5, "Showing you the changes", "Nothing has been changed so far.")
    new_key = set_ip = True
    if now.keys:
        say(f"\n      The switch already has RSA keys: {', '.join(now.keys)}")
        say("      Keeping them is fine if SSH already worked. New ones make your PC warn once that")
        say("      the switch's identity changed.")
        new_key = ask_yes(ask, "Replace the existing RSA keys?")
    if now.vlan1_ip and (now.vlan1_ip, now.vlan1_mask) != (s.ip, s.mask):
        say(f"\n      Vlan1 already has the address {now.vlan1_ip} {now.vlan1_mask or '(from DHCP)'}.")
        set_ip = ask_yes(ask, f"Replace it with {s.ip} {s.mask}?")
    final_ip = s.ip if set_ip else now.vlan1_ip
    final_mask = s.mask if set_ip else now.vlan1_mask or s.mask

    commands = config_commands(s, passwords, new_key, set_ip)
    say(f"\n      Hostname:   {now.hostname or '(none)'} -> {s.hostname}")
    say(f"      Domain:     {now.domain or '(none)'} -> {s.domain}")
    say(f"      Vlan1 IP:   {now.vlan1_ip or '(none)'} -> {final_ip}")
    say(f"      RSA keys:   {'make new 2048-bit keys' if new_key else 'keep the existing ones'}")
    say("      Remote login will accept SSH only, so Telnet stops working.")
    say("\n      Exact commands:")
    print_commands(commands)
    say(f"      Then, if the checks pass: {SAVE_COMMAND}\n")
    if ask("Type yes to apply these changes: ").strip().lower() != "yes":
        raise Cancelled("Nothing was changed.")

    step(6, "Applying the changes", "One command at a time, checking the answer to each.")
    # The switch may have logged us out while waiting for the yes.
    con.to_privileged(s.username, passwords, ask, boot_timeout)
    con.command("terminal length 0")
    con.hosts.add(s.hostname)
    replace_question = re.compile(r"replace them\?\s*\[yes/no\]:?$", re.I)
    done = []
    try:
        for cmd in commands:
            say(f"      {cmd.label}")
            is_key = cmd.text.startswith("crypto key generate")
            if is_key:
                say("        (making keys can take a few minutes)")
            output = con.command(
                cmd.text, cmd.mode, cmd.shown, strict=True, idle=600 if is_key else 30, total=600,
                answers=[(replace_question, lambda: "yes" if now.keys and new_key else "no")])
            if is_key and "[OK]" not in output:
                raise Stop("The switch didn't report OK after making the RSA keys.")
            done.append(cmd.label)
        step(7, "Checking the result", "I ask the switch itself whether everything is in place.")
        problems = verify_all(con, final_ip)
        if problems:
            raise Stop("Some checks failed:\n  - " + "\n  - ".join(problems))
    except (Stop, KeyboardInterrupt, OSError) as problem:
        con.leave_config_mode()
        reason = "You stopped the script." if isinstance(problem, KeyboardInterrupt) else str(problem)
        raise Stop(f"{reason}\n\nNothing was saved: the switch's startup configuration is unchanged.\n"
                   f"{len(done)} of {len(commands)} commands are active until the switch loses "
                   "power.") from None

    step(8, "Saving", "This makes the settings survive a power cut.")

    def overwrite():
        say("      The saved settings were written by a different software version.")
        return "" if ask_yes(ask, "Overwrite them?") else "n"

    try:
        output = con.command(SAVE_COMMAND, strict=True, idle=120, answers=[
            (re.compile(r"Destination filename \[startup-config\]\?$", re.I), lambda: ""),
            (re.compile(r"Overwrite the previous NVRAM.*\[confirm\]$", re.I), overwrite)])
        problem = "" if "[OK]" in output else "The switch didn't report OK."
    except (Stop, KeyboardInterrupt, OSError) as error:
        problem = str(error) or "You stopped the script."
    if problem:
        raise Stop(f"{problem}\n\nSSH is on, but I couldn't confirm the save, so the settings may be "
                   "lost if the switch loses power. Run this script again.")
    say("      The switch reported OK.")
    print_next_steps(s.username, final_ip, final_mask)


def ssh_command(username: str, ip: str) -> str:
    """The switch only offers older algorithms, which today's ssh leaves out unless asked.

    The last two are needed for older switch software, such as 15.0(2a)EX5. "+" adds an
    algorithm to the normal ones, so newer software still gets something better.
    """
    return ('ssh "-oKexAlgorithms=+diffie-hellman-group14-sha1" "-oHostKeyAlgorithms=+ssh-rsa" '
            f'"-oCiphers=+aes256-cbc" "-oMACs=+hmac-sha1" {username}@{ip}')


def print_next_steps(username: str, ip: str, mask: str) -> None:
    say(f"""
DONE. SSH is set up. Now test it from your laptop:

 1. Connect an Ethernet cable from your laptop to any normal port on the switch.
    The light can take about 30 seconds to turn green.
 2. Give your laptop's Ethernet adapter this address:
      IP address: {laptop_address(ip, mask)}    Mask: {mask}    Gateway: leave blank
 3. In PowerShell, check that the switch answers:
      ping {ip}
 4. Then log in. Type yes if asked to trust the switch, then your SSH password:
      {ssh_command(username, ip)}""")


# ---------------------------------------------------------------- questions and options

def has_keyboard() -> bool:
    """True when a person can type answers. Windows wrongly calls the empty NUL input a terminal."""
    if sys.stdin is None or not sys.stdin.isatty():
        return False
    if os.name != "nt":
        return True
    import ctypes
    import msvcrt
    handle = ctypes.c_void_p(msvcrt.get_osfhandle(sys.stdin.fileno()))
    return bool(ctypes.windll.kernel32.GetConsoleMode(handle, ctypes.byref(ctypes.c_uint32())))


def ask_value(ask, label: str, check, default: str = "") -> str:
    while True:
        value = ask(f"{label}{f' [{default}]' if default else ''}: ").strip() or default
        try:
            return check(value)
        except ValueError as error:
            say(str(error))


def choose_port(ask) -> str:
    names = [port.device for port in show_ports()]
    if not names:
        raise Stop("There is no COM port to use.")

    def check(value):
        value = f"COM{value}" if value.isdigit() else value.upper()
        if value not in names:
            raise ValueError(f"Choose one of: {', '.join(names)}")
        return value

    return ask_value(ask, "COM port", check, names[0] if len(names) == 1 else "")


def get_settings(args, ask, interactive: bool) -> Settings:
    wanted = [("hostname", "Hostname, the switch's name (example: SW1)", check_hostname, ""),
              ("domain", "Domain name (example: lab.local)", check_domain, ""),
              ("username", "SSH username (example: admin)", check_username, ""),
              ("ip", "Switch IP address", check_ip, DEFAULT_IP),
              ("mask", "Subnet mask", check_mask, DEFAULT_MASK)]
    values = {}
    for name, label, check, default in wanted:
        given = getattr(args, name)
        if given is not None:
            values[name] = check(given)
        elif interactive:
            values[name] = ask_value(ask, label, check, default)
        elif default:
            values[name] = default
        else:
            raise ValueError(f"Add --{name}.")
    check_ip_in_subnet(values["ip"], values["mask"])
    return Settings(**values)


def parse_args(argv):
    parser = argparse.ArgumentParser(
        description="Enable SSH on a Cisco Catalyst 2960X over its console cable.",
        epilog=f"Passwords come from {ENABLE_VAR} and {SSH_VAR}, or from the password file. "
               "There is no option to type them here, on purpose.")
    parser.add_argument("--list-ports", action="store_true", help="show the detected COM ports and exit")
    parser.add_argument("--make-password-file", action="store_true",
                        help="create an empty password file for you to fill in, and exit")
    parser.add_argument("--dry-run", action="store_true", help="print the commands without sending them")
    parser.add_argument("--check", action="store_true",
                        help="connect and read only: check the switch, save a backup, change nothing")
    parser.add_argument("--port", help="COM port, such as COM3")
    parser.add_argument("--hostname")
    parser.add_argument("--domain")
    parser.add_argument("--username")
    parser.add_argument("--ip", help=f"default {DEFAULT_IP}")
    parser.add_argument("--mask", help=f"default {DEFAULT_MASK}")
    parser.add_argument("--password-file", type=Path, default=PASSWORD_FILE)
    parser.add_argument("--backup-dir", type=Path, default=BACKUP_DIR)
    parser.add_argument("--boot-timeout", type=float, default=900, metavar="SECONDS",
                        help="how long to wait for a starting switch (default 900)")
    return parser.parse_args(argv)


def main(argv=None, open_port=open_serial, ask=None, clock=time.monotonic) -> int:
    args = parse_args(argv)
    interactive = ask is not None or has_keyboard()
    ask = ask or input
    port = None
    try:
        if args.make_password_file:
            make_password_file(args.password_file)
            return 0
        if args.list_ports:
            show_ports()
            return 0
        if not interactive and not args.dry_run and not (args.check and args.port):
            raise Stop("A real run needs you at the keyboard, because it waits for your yes. "
                       "Run this in your own PowerShell window.")
        if args.dry_run:
            dry_run(get_settings(args, ask, interactive), args.port, args.password_file)
            return 0
        port_name = args.port or choose_port(ask)
        if args.check:
            username = check_username(args.username) if args.username else ""
            passwords = load_passwords(args.password_file, required=False)
            say(f"CHECK ONLY: nothing will be changed.\nOpening {port_name} at 9600 baud.")
            port = open_port(port_name)
            check_only(Console(port, clock), username, passwords, args.backup_dir, args.boot_timeout)
            return 0
        settings = get_settings(args, ask, interactive)
        passwords = load_passwords(args.password_file)
        check_not_a_name(passwords, settings, args.password_file, ask)
        say(f"Opening {port_name} at 9600 baud.")
        port = open_port(port_name)
        configure(Console(port, clock), settings, passwords, ask, args.backup_dir, args.boot_timeout)
        return 0
    except ModuleNotFoundError as error:
        if error.name != "serial":
            raise
        say("The pyserial library is missing. Install it with:\n  python -m pip install pyserial")
        return 1
    except (Stop, ValueError) as problem:
        say(f"\nSTOPPED: {problem}")
        return 1
    except Cancelled as reason:
        say(f"\nCancelled. {reason}")
        return 3
    except (KeyboardInterrupt, EOFError):
        say("\nStopped by you.")
        return 3
    except OSError as error:  # pyserial's errors are OSErrors too
        say(f"\nSTOPPED: I lost contact with the switch or couldn't use a file. Check the cable.\n"
            f"  Details: {error}")
        return 1
    except Exception:
        say("\nSTOPPED by a bug in this script:\n" + traceback.format_exc())
        return 1
    finally:
        if port is not None:
            port.close()


if __name__ == "__main__":
    sys.exit(main())
