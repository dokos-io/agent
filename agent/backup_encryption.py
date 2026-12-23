"""@dokos: client-side age encryption of offsite backups.

Press sends `age_recipients` (age public keys) in the offsite payload. Each backup file is
then encrypted to all recipients before it leaves the server, and only the `.age` file is
uploaded. The servers hold public keys only for the upload. A restore decrypts the downloaded
files with the identity file named in the agent config (`backup_age_identity_file`), or with
the default identity file `secrets/backup-age-identity` in the agent directory.

Fail closed: when recipients are set and encryption fails, the backup job fails. A plain
file is never uploaded in its place.
"""

from __future__ import annotations

import contextlib
import os
import shutil
import subprocess
import tempfile

from agent.exceptions import AgentException

AGE_SUFFIX = ".age"
RECIPIENT_PREFIX = "age1"
DEFAULT_IDENTITY_FILE = os.path.join("secrets", "backup-age-identity")


def get_identity_file(server) -> str:
    """Return the identity file that decrypts backups on this server.

    `agent setup config` writes a new config.json without `backup_age_identity_file`, so the
    default file in the agent directory keeps restores working after it.
    """
    return server.config.get("backup_age_identity_file") or os.path.join(
        server.directory, DEFAULT_IDENTITY_FILE
    )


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


def encrypt_backup_files(backup_files: dict, offsite: dict | None) -> dict[str, str]:
    """Encrypt every backup file when the offsite payload has recipients, before any upload.

    Return the path to upload for each backup type. An encrypted entry gets the `.age` name
    and size in "file" and "size", because press keys the Remote File on "file". The caller
    removes the `.age` files after the upload (see `remove_encrypted_files`).
    """
    recipients = get_age_recipients(offsite)
    upload_paths = {backup_type: backup_file["path"] for backup_type, backup_file in backup_files.items()}
    if not recipients:
        return upload_paths
    try:
        for backup_type, backup_file in backup_files.items():
            upload_paths[backup_type] = encrypt_file(backup_file["path"], recipients)
    except Exception:
        remove_encrypted_files(upload_paths)
        raise
    for backup_type, backup_file in backup_files.items():
        backup_file["file"] = os.path.basename(upload_paths[backup_type])
        backup_file["size"] = os.path.getsize(upload_paths[backup_type])
        backup_file["encryption"] = "age"
    return upload_paths


def remove_encrypted_files(upload_paths: dict[str, str]):
    for path in upload_paths.values():
        if path.endswith(AGE_SUFFIX):
            _remove(path)


def decrypt_file(path: str, identity_file: str | None) -> str:
    """Decrypt a `.age` file next to itself, remove the encrypted file and return the plain path."""
    if not path.endswith(AGE_SUFFIX):
        return path
    if not identity_file or not os.path.isfile(identity_file):
        raise AgentException(
            {
                "traceback": "This backup is encrypted, but the agent has no readable identity file "
                "to decrypt it (backup_age_identity_file in the agent config, or "
                f"{DEFAULT_IDENTITY_FILE} in the agent directory)"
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


def prepare_download(files: list[dict], destination: dict, identity_file: str, directory: str) -> list[dict]:
    """Decrypt encrypted backup files and upload plain copies that the customer can download.

    Each item of `files` holds `url`, the download link of the `.age` object, and `key`, the
    object key of the plain copy. `destination` holds `bucket` and `auth` of the download
    bucket, which deletes its objects after a day. Return the key and size of each copy.
    The decrypted files are removed from the server, also when a file fails.
    """
    from agent.offsite import get_s3_client
    from agent.utils import download_file

    work_directory = tempfile.mkdtemp(prefix="agent-backup-download-", dir=directory)
    try:
        s3 = get_s3_client(destination["auth"])
        prepared = []
        for file in files:
            plain = decrypt_file(download_file(file["url"], prefix=work_directory), identity_file)
            s3.upload_file(plain, destination["bucket"], file["key"])
            prepared.append({"key": file["key"], "size": os.path.getsize(plain)})
            _remove(plain)
        return prepared
    finally:
        shutil.rmtree(work_directory, ignore_errors=True)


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
