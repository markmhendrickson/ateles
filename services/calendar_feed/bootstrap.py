"""Prepare the mounted volume, then run the service without root privileges."""
import os
import pwd
import stat
from pathlib import Path

from . import server, storage, whitelist


def main():
    user = pwd.getpwnam('feed')
    data_dir = Path('/data/feeds')
    deny_list = Path('/data/deny.json')
    data_dir.mkdir(parents=True, exist_ok=True)
    if data_dir.parent.is_symlink() or data_dir.is_symlink():
        raise ValueError('Data directory must not be a symlink')
    os.chown(data_dir.parent, user.pw_uid, user.pw_gid)
    os.chown(data_dir, user.pw_uid, user.pw_gid)
    if deny_list.is_symlink() or not stat.S_ISREG(deny_list.stat().st_mode):
        raise ValueError('Deny list must be a regular file')
    os.chown(deny_list, user.pw_uid, user.pw_gid)
    os.setgroups([])
    os.setgid(user.pw_gid)
    os.setuid(user.pw_uid)
    whitelist.scan([], storage.read(deny_list))
    server.main()


if __name__ == '__main__':
    main()
