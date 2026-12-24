# Enable SSH on a Cisco Catalyst 2960X over its console cable

A blank switch has no IP address, so the only way in is the console cable. This project sets up SSH
over that cable from a Windows PC. It is a [Claude Code](https://claude.com/claude-code) skill, but
the script also works on its own.

It sets the hostname, admin password, domain name, a 2048-bit RSA key, SSH version 2, one user, and an
IP address on VLAN 1. Remote login then accepts SSH only, so Telnet stops working.

> **Status:** the full setup has run successfully on one real switch: a blank WS-C2960X-48LPD-L with
> software 15.0(2a)EX5. Other situations, such as a switch that is already configured, have only been
> tested with the simulated switch in `tests/`.

## What you need

- Windows with [Python](https://www.python.org/downloads/) 3.10 or newer (tested with 3.12)
- A console cable. The settings are 9600 baud, 8 data bits, no parity, 1 stop bit, no flow control
- A Catalyst 2960X whose software name contains `k9`. Other versions can't do SSH
- Optional: [Claude Code](https://claude.com/claude-code), to be guided through it

## Install

In PowerShell, download the project with [Git](https://git-scm.com/downloads):

```powershell
git clone https://github.com/Bisaam/cisco-2960x-ssh.git
```

```powershell
cd cisco-2960x-ssh
```

```powershell
python install.py
```

No Git? Choose **Code > Download ZIP** on the GitHub page, extract it, open PowerShell in the extracted
folder and run `python install.py`.

The installer adds pyserial, copies the skill to `~/.claude/skills/cisco-2960x-ssh`, and runs the tests
against a simulated switch. It doesn't touch your COM ports. To update later, run `git pull` and
`python install.py` again.

## Use it with Claude Code

Start a new session and ask: *"Enable SSH on my Cisco 2960X."* Claude asks for the settings, shows a
dry run, and guides you from there.

## Use it on its own

Run these from the project folder.

1. Create the password file, then open it with the `notepad` command that is printed and fill it in:

   ```powershell
   python scripts\enable_ssh.py --make-password-file
   ```

2. See the commands without sending anything. The script asks for the hostname and other settings:

   ```powershell
   python scripts\enable_ssh.py --dry-run
   ```

3. Plug in the cable, close PuTTY, and let the script look at the switch without changing anything:

   ```powershell
   python scripts\enable_ssh.py --check
   ```

4. Run it for real. Nothing changes until you type `yes`:

   ```powershell
   python scripts\enable_ssh.py
   ```

At the end it prints how to connect your laptop and log in. The login command is long because this
switch only offers older SSH algorithms, which today's `ssh` leaves out unless you name them:

```powershell
ssh "-oKexAlgorithms=+diffie-hellman-group14-sha1" "-oHostKeyAlgorithms=+ssh-rsa" "-oCiphers=+aes256-cbc" "-oMACs=+hmac-sha1" admin@192.168.10.1
```

`--help` lists all options, and
[SKILL.md](SKILL.md) has a troubleshooting table.

## Safety

- Passwords come from `passwords.env` in `%USERPROFILE%\cisco-2960x-ssh`, or from the environment
  variables `SWITCH_ENABLE_PASSWORD` and `SWITCH_SSH_PASSWORD`. They are never printed, and there is no
  option to pass them on the command line.
- The current configuration is backed up to `%USERPROFILE%\cisco-2960x-ssh\backups` before any change.
  Backups contain scrambled passwords, so keep them private.
- Every command must succeed before the next one is sent. The settings are saved only after `show ip
  ssh`, `show ip interface brief` and the remote login lines have been checked.
- Existing RSA keys or a different IP address are replaced only if you agree.
- It never erases the configuration, deletes files or reloads the switch.

## Test it without a switch

The tests use a simulated switch and never open a COM port:

```powershell
python tests\test_enable_ssh.py
```

To practise by hand, start the simulated switch in one window:

```powershell
python tests\fake_switch.py
```

Then connect to it from a second window:

```powershell
python scripts\enable_ssh.py --port socket://127.0.0.1:2960
```

## Files

| File | Purpose |
|---|---|
| `SKILL.md` | Instructions for Claude, and troubleshooting |
| `install.py` | Installs the skill and pyserial, then runs the tests |
| `scripts/enable_ssh.py` | The script that talks to the switch |
| `tests/fake_switch.py` | The simulated switch |
| `tests/test_enable_ssh.py` | The tests |

## License

[MIT](LICENSE). Not affiliated with Cisco.
