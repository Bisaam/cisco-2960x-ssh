---
name: cisco-2960x-ssh
description: Enable and set up SSH on a Cisco Catalyst 2960X (WS-C2960X) switch over its USB or RJ45 console cable, from Windows. Use whenever the user wants to turn on, configure or fix SSH or remote login on a 2960X, do first-time setup of a blank or factory-reset 2960X that has no IP address, or reach a Catalyst 2960X through a COM port or console cable, even if they only say "my Cisco switch" and a 2960X has come up.
---

# Enable SSH on a Catalyst 2960X over the console cable

`scripts/enable_ssh.py` does the switch work. You collect the inputs, start it, and explain what is
happening. The user is learning: before each step, say in one or two plain sentences what it does
and why. Explain a term such as "enable mode" or "VLAN" the first time it comes up.

## Rules

- **Passwords stay with the user.** Don't ask for them in chat, and don't open, print or search
  `passwords.env`. The script reads it and hides the values. If the user pastes a password anyway,
  don't use it; suggest choosing a different one.
- **The user types the final `yes`.** A real run stops at a question that only they answer. Don't
  pipe in an answer or work around the keyboard check.
- **Nothing touches the switch until the user says so in chat.** Listing ports and dry runs are fine:
  neither opens the port. `--check` does connect, but only reads.
- **Never erase the configuration, delete files or reload the switch**, and don't suggest it as a fix.
- Backups contain scrambled passwords. Don't paste them into chat.

## Steps

In the commands below, `<script>` is the full path to `scripts/enable_ssh.py` in this skill's folder.

1. **Check pyserial**, the library that talks to the cable: `python -c "import serial"`. If it is
   missing: `python -m pip install pyserial`. Do this in the window the real run will use: inside the
   desktop app, your own shell can have a private copy that the user's PowerShell doesn't see.

2. **List the COM ports**: `python <script> --list-ports`. The script marks likely console cables. If
   several could be right, have the user unplug the cable, list again, and see which one disappears.

3. **Ask for the inputs**: COM port, hostname (SW1), domain name (lab.local), SSH username (admin), IP
   (default 192.168.10.1) and mask (default 255.255.255.0). The values in brackets are examples.

4. **Prepare the passwords.** Run `python <script> --make-password-file`, then have the user open the
   file with the `notepad` command it prints, fill it in and save it. The environment variables
   `SWITCH_ENABLE_PASSWORD` and `SWITCH_SSH_PASSWORD` also work, and win over the file.

5. **Dry run.** Go through the output with the user. It also says whether the passwords are usable.

   ```powershell
   python <script> --dry-run --port COM5 --hostname SW1 --domain lab.local --username admin --ip 192.168.10.1 --mask 255.255.255.0
   ```

6. **Read-only check, once the user says go.** Have them close PuTTY and connect the cable to the switch
   port marked CONSOLE. This finds the switch's state, checks for k9 and saves a backup, but changes
   nothing. On a blank switch it works before the passwords are filled in.

   ```powershell
   python <script> --check --port COM5
   ```

7. **Real run.** Use the dry run's command without `--dry-run`. Keep every option filled in, so the
   user only has to read the list of changes and type `yes`. It needs a window the user can type in:
   start it in the app's Terminal panel if you have a tool for that, otherwise give them the command
   for their own PowerShell window. If the script warns that a password is easy to guess, explain why
   that matters; keeping it is the user's choice.

8. **Test the login.** The script prints these steps with the right values; walk the user through them:
   - Connect an Ethernet cable from the laptop to any normal switch port.
   - Give the laptop's Ethernet adapter a free address in the same subnet, such as 192.168.10.2, mask
     255.255.255.0, gateway blank. Settings > Network & internet > Ethernet > IP assignment > Edit >
     Manual > IPv4. Afterwards, set it back to Automatic (DHCP).
   - `ping 192.168.10.1`
   - Log in from PowerShell. The options are needed because this switch only offers older algorithms:

     ```powershell
     ssh "-oKexAlgorithms=+diffie-hellman-group14-sha1" "-oHostKeyAlgorithms=+ssh-rsa" "-oCiphers=+aes256-cbc" "-oMACs=+hmac-sha1" admin@192.168.10.1
     ```

## What the script does

It works out the switch's state (starting up, setup wizard, login, any prompt), enters enable mode,
checks for a k9 image, saves a backup in `~/cisco-2960x-ssh/backups`, shows the changes and waits for
`yes`. It applies them one at a time, runs three checks, and saves only if all three pass. It asks
before replacing RSA keys or an IP address, so running it again is safe. If something fails, it names
the command that caused it and doesn't save.

## Troubleshooting

| Problem | What to do |
|---|---|
| No COM ports found | Plug the cable in again. In Device Manager, a yellow warning sign means it needs a driver. |
| Port in use | Close PuTTY or any other window using the port. |
| Switch sends nothing | An idle console needs a few Enters to wake up; the script presses several. If it stays silent, check power, the CONSOLE port and the COM number. If the SYST light is blinking, it is still starting. |
| Unreadable characters | The console speed isn't 9600, or it is the wrong COM port. |
| Existing enable password is different | Put the switch's current one in the password file. |
| No k9 in the software name | This software can't do SSH. The switch needs a k9 image first. |
| Ping fails | Wait 30 seconds after connecting. Check the laptop's address and that the switch port is in VLAN 1. Turn Wi-Fi off if it also uses 192.168.10.x. |
| `no matching cipher found` or `no matching MAC found` | Use the full command from step 8, including `-oCiphers` and `-oMACs`. |
| `no matching key exchange method` | Use `"-oKexAlgorithms=+diffie-hellman-group14-sha1,diffie-hellman-group1-sha1"`. |
| `REMOTE HOST IDENTIFICATION HAS CHANGED` | Expected after replacing the RSA keys: `ssh-keygen -R <ip>`, then log in again. If the keys weren't replaced, stop and check the address belongs to this switch. |
| `Permission denied` | Check the username and SSH password, then run the script again to set the password. |

## Testing without a switch

After changing the script, run `python tests/test_enable_ssh.py` from this folder. It uses a pretend
switch and never opens a COM port. To practise, run `python tests/fake_switch.py` in one window and
the script with `--port socket://127.0.0.1:2960` in another.
