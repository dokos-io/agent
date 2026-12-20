"""@dokos: client-side age encryption of offsite backups.

Press sends `age_recipients` (age public keys) in the offsite payload. Each backup file is
then encrypted to all recipients before it leaves the server, and only the `.age` file is
uploaded. The servers hold public keys only for the upload. A restore decrypts the downloaded
files with the identity file named in the agent config (`backup_age_identity_file`).

Fail closed: when recipients are set and encryption fails, the backup job fails. A plain
file is never uploaded in its place.
"""

from __future__ import annotations

import contextlib
import os
import subprocess

from agent.exceptions import AgentException

AGE_SUFFIX = ".age"
RECIPIENT_PREFIX = "age1"


def get_age_recipients(offsite: dict | None) -> list[str]:
    """Return the age recipients of an offsite payload. Raise if one is not an age public key."""
    if not offsite:
        return []
    recipients = offsite.get("age_recipients") or []
    if isinstance(recipients, str):
        recipients = recipients.split()
    recipients = [r.strip() for r in recipients if r and r.strip()]
    invalid = [r for r in recipients if not r.startswith(RECIPIENT_PREFIX) or any(c.isspace() for c in r)]
    if invalid:
        # Never echo the value: a private key pasted by mistake must not reach the job log.
        raise AgentException({"traceback": f"{len(invalid)} backup age recipient(s) are not age public keys"})
    return recipients


def encrypt_file(path: str, recipients: list[str]) -> str:
    """Encrypt `path` to every recipient. Return the path of the `.age` file next to it."""
    if not recipients:
        raise AgentException({"traceback": "Backup encryption needs at least one age recipient"})
    encrypted = path + AGE_SUFFIX
    command = ["age", "--encrypt"]
    for recipient in recipients:
        command += ["--recipient", recipient]
    command += ["--output", encrypted, path]
    _run(command, encrypted, f"encrypt {os.path.basename(path)}")
    if not os.path.isfile(encrypted) or os.path.getsize(encrypted) == 0:
        _remove(encrypted)
        raise AgentException({"traceback": f"age wrote no output for {os.path.basename(path)}"})
    return encrypted


def decrypt_file(path: str, identity_file: str | None) -> str:
    """Decrypt a `.age` file next to itself, remove the encrypted file and return the plain path."""
    if not path.endswith(AGE_SUFFIX):
        return path
    if not identity_file or not os.path.isfile(identity_file):
        raise AgentException(
            {
                "traceback": "This backup is encrypted, but the agent config has no readable "
                "backup_age_identity_file to decrypt it"
            }
        )
    plain = path[: -len(AGE_SUFFIX)]
    _run(
        ["age", "--decrypt", "--identity", identity_file, "--output", plain, path],
        plain,
        f"decrypt {os.path.basename(path)}",
    )
    _remove(path)
    return plain


def _run(command: list[str], output: str, action: str):
    try:
        result = subprocess.run(command, capture_output=True, text=True, check=False)
    except FileNotFoundError as e:
        raise AgentException({"traceback": "Backup encryption needs the age binary on PATH"}) from e
    if result.returncode != 0:
        _remove(output)
        raise AgentException({"traceback": f"age could not {action}: {result.stderr.strip()}"})


def _remove(path: str):
    with contextlib.suppress(FileNotFoundError):
        os.remove(path)
