#!/usr/bin/env python3
"""Configure local Zabbix agent checks for PHP and the local database.

Run as root. No database accounts, credentials, firewall rules, packages,
filesystem permissions, Zabbix hosts or templates are created or changed.
"""
import fnmatch
import grp
import os
import pwd
import re
import shlex
import shutil
import stat
import subprocess
import sys
import time

PHP_KEY = 'bitrix.php.version'
DB_KEY = 'bitrix.mysql.version'
DATADIR = '/var/lib/mysql'
HELPER = '/usr/local/libexec/zabbix-bitrix-db-version.py'
SNIPPET_NAME = 'userparameter_bitrix_info.conf'
HELPER_CONTENT = r'''#!/usr/bin/env python3
"""Read the local MySQL-compatible server's public initial handshake."""
import os
import socket
import sys

SOCKETS = ('/var/lib/mysqld/mysqld.sock', '/var/lib/mysql/mysql.sock',
           '/run/mysqld/mysqld.sock',
           '/var/run/mysqld/mysqld.sock', '/var/run/mysql/mysql.sock',
           '/tmp/mysql.sock')

def read_exact(conn, length):
    chunks = []
    while length:
        part = conn.recv(length)
        if not part:
            raise ValueError('incomplete server greeting')
        chunks.append(part)
        length -= len(part)
    return b''.join(chunks)

def greeting(conn):
    conn.settimeout(2)
    header = read_exact(conn, 4)
    length = int.from_bytes(header[:3], 'little')
    if length < 3 or length > 65536 or header[3] != 0:
        raise ValueError('invalid server greeting')
    data = read_exact(conn, length)
    if data[0] != 10:
        raise ValueError('not a MySQL-compatible protocol 10 greeting')
    version, sep, _ = data[1:].partition(b'\x00')
    if not sep or not version or len(version) > 160:
        raise ValueError('invalid server version')
    text = version.decode('ascii')
    if any(ord(c) < 32 or ord(c) > 126 for c in text):
        raise ValueError('invalid server version characters')
    return text

def main():
    targets = [(socket.AF_UNIX, p) for p in SOCKETS if os.path.exists(p)]
    targets.append((socket.AF_INET, ('127.0.0.1', 3306)))
    for family, address in targets:
        try:
            with socket.socket(family, socket.SOCK_STREAM) as conn:
                conn.settimeout(2)
                conn.connect(address)
                print(greeting(conn))
                return 0
        except (OSError, ValueError, UnicodeError):
            continue
    print('Local MySQL/MariaDB greeting unavailable', file=sys.stderr)
    return 1

if __name__ == '__main__':
    sys.exit(main())
'''


def fail(message):
    raise RuntimeError(message)


def run(argv, timeout=30, check=True):
    p = subprocess.run(argv, universal_newlines=True, stdout=subprocess.PIPE,
                       stderr=subprocess.PIPE, timeout=timeout)
    if check and p.returncode:
        fail('%s failed (exit %s): %s' %
             (os.path.basename(argv[0]), p.returncode, p.stderr.strip()[:400]))
    return p


def trusted_directory(path):
    real = os.path.realpath(path)
    if real != path or not os.path.isdir(path):
        return False
    st = os.stat(path)
    return st.st_uid == 0 and not (stat.S_IMODE(st.st_mode) & 0o022)


def parse_agent_config(cmdline, default):
    result = default
    for i, arg in enumerate(cmdline):
        if arg in ('-c', '--config'):
            if i + 1 >= len(cmdline):
                fail('Agent configuration argument is missing')
            result = cmdline[i + 1]
        elif arg.startswith('--config='):
            result = arg.split('=', 1)[1]
    if not os.path.isabs(result):
        fail('Agent config path is not absolute')
    return result


def choose_include(config_text, snippet_name):
    """Use a trusted existing Include directory; never guess nested includes."""
    for line in config_text.splitlines():
        match = re.match(r'^\s*Include\s*=\s*(.*?)\s*$', line)
        if not match:
            continue
        value = match.group(1).strip().strip('"\'')
        if not value.startswith('/'):
            continue
        if os.path.isdir(value) and trusted_directory(value):
            return value
        parent, pattern = os.path.split(value)
        if parent and fnmatch.fnmatchcase(snippet_name, pattern) and trusted_directory(parent):
            return parent
    return None


def service_info():
    active = []
    for service, agent, default in (
        ('zabbix-agent', 'zabbix_agentd', '/etc/zabbix/zabbix_agentd.conf'),
        ('zabbix-agent2', 'zabbix_agent2', '/etc/zabbix/zabbix_agent2.conf'),
    ):
        if run(['systemctl', 'is-active', '--quiet', service], check=False).returncode == 0:
            active.append((service, agent, default))
    if len(active) != 1:
        fail('Expected exactly one running Zabbix agent service; found: %s' %
             (', '.join(a[0] for a in active) or 'none'))
    service, expected, default = active[0]
    pid_text = run(['systemctl', 'show', service, '--property=MainPID']).stdout.strip().partition('=')[2]
    if not pid_text.isdigit() or int(pid_text) < 2:
        fail('Cannot determine the agent MainPID')
    proc = '/proc/' + pid_text
    exe = os.path.realpath(os.readlink(proc + '/exe'))
    if os.path.basename(exe) != expected or not os.access(exe, os.X_OK):
        fail('Unexpected agent executable: ' + exe)
    with open(proc + '/cmdline', 'rb') as f:
        args = [os.fsdecode(x) for x in f.read().split(b'\0') if x]
    with open(proc + '/status', encoding='utf-8') as f:
        uid_line = next((x for x in f if x.startswith('Uid:')), '')
    uid_fields = uid_line.split()
    if len(uid_fields) < 3 or not uid_fields[2].isdigit():
        fail('Cannot determine the effective agent UID')
    agent_user = pwd.getpwuid(int(uid_fields[2])).pw_name
    config = parse_agent_config(args, default)
    if os.path.realpath(config) != config or not os.path.isfile(config):
        fail('Agent configuration is missing or is a symlink: ' + config)
    return service, exe, config, agent_user


def make_snippet(python, php):
    return ('# Managed by setup-zabbix-bitrix-monitoring.py\n'
            '# PHP is CLI; database version is the local server greeting.\n'
            'UserParameter=%s,%s -n -r %s\n'
            'UserParameter=%s,%s %s\n' %
            (PHP_KEY, shlex.quote(php), shlex.quote('echo PHP_VERSION;'),
             DB_KEY, shlex.quote(python), shlex.quote(HELPER))).encode()


def create_exclusive(path, content, mode):
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_NOFOLLOW', 0)
    fd = os.open(path, flags, mode)
    try:
        with os.fdopen(fd, 'wb') as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
    except BaseException:
        try:
            os.unlink(path)
        except OSError:
            pass
        raise


def existing_identical(path, expected):
    if not os.path.lexists(path):
        return False
    st = os.lstat(path)
    if not stat.S_ISREG(st.st_mode) or st.st_uid != 0 or stat.S_IMODE(st.st_mode) & 0o022:
        fail('Unsafe existing file: ' + path)
    with open(path, 'rb') as f:
        content = f.read()
    if content != expected:
        fail('Existing file differs; refusing to overwrite: ' + path)
    return True


def agent_test(agent, config, key, agent_user, timeout=30):
    p = run(['runuser', '-u', agent_user, '--', agent, '-c', config, '-t', key],
            timeout=timeout, check=False)
    output = (p.stdout + p.stderr).strip()
    good = p.returncode == 0 and 'ZBX_NOTSUPPORTED' not in output and bool(re.search(r'\[[sutmfd]\|[^\]]+\]', output))
    return good, output[:500]


def main():
    if len(sys.argv) > 1:
        print('Usage: sudo python3 setup-zabbix-bitrix-monitoring.py')
        return 2
    if os.geteuid() != 0:
        fail('Run this script as root')
    for cmd in ('systemctl', 'runuser'):
        if not shutil.which(cmd):
            fail('Required command not found: ' + cmd)
    python = shutil.which('python3')
    php = shutil.which('php')
    if not python or not php:
        fail('python3 and PHP CLI must already be installed; no packages will be installed')
    if not os.path.isabs(php) or not os.path.isabs(python):
        fail('Cannot determine absolute interpreter paths')
    print('Backup notice: this script does not create a backup; verify your own recovery option before use.', flush=True)
    service, agent, config, agent_user = service_info()
    print('Agent effective user: %s' % agent_user, flush=True)
    already_member = False
    if agent_user == 'zabbix':
        print('Security notice: membership in mysql may grant access to database files.', flush=True)
        for cmd in ('usermod', 'gpasswd'):
            if not shutil.which(cmd):
                fail('Required command not found: ' + cmd)
        user, group = pwd.getpwnam('zabbix'), grp.getgrnam('mysql')
        already_member = user.pw_gid == group.gr_gid or 'zabbix' in group.gr_mem
    else:
        print('Agent user is not zabbix; mysql group membership will not be changed.', flush=True)
    run([agent, '-c', config, '-T'])
    with open(config, 'rb') as f:
        original_config = f.read()
    text = original_config.decode('utf-8')
    base = os.path.dirname(config)
    if not trusted_directory(base):
        fail('Config directory must be root-owned and not group/world writable: ' + base)
    include = choose_include(text, SNIPPET_NAME)
    add_include = include is None
    if add_include:
        include = base
    snippet = os.path.join(include, SNIPPET_NAME)
    helper_dir = os.path.dirname(HELPER)
    if not trusted_directory(helper_dir):
        fail('Helper directory must already exist and be root-owned, without group/world write: ' + helper_dir)
    helper_content = HELPER_CONTENT.encode('utf-8')
    snippet_content = make_snippet(python, php)
    helper_exists = existing_identical(HELPER, helper_content)
    snippet_exists = existing_identical(snippet, snippet_content)
    if add_include and snippet_exists:
        fail('Existing snippet is not included by the main configuration; inspect manually')
    changed = False
    created = []
    appended = b''
    added_group = False
    committed = False
    restart_attempted = False
    try:
        if not helper_exists:
            create_exclusive(HELPER, helper_content, 0o755)
            created.append(HELPER)
            changed = True
        if not snippet_exists:
            create_exclusive(snippet, snippet_content, 0o644)
            created.append(snippet)
            changed = True
        restorecon = shutil.which('restorecon')
        if restorecon and created:
            run([restorecon, '-F'] + created)
        if add_include:
            with open(config, 'rb') as f:
                if f.read() != original_config:
                    fail('Agent configuration changed concurrently')
            appended = (b'' if not original_config or original_config.endswith(b'\n') else b'\n') + ('Include=%s\n' % snippet).encode()
            fd = os.open(config, os.O_WRONLY | os.O_APPEND | getattr(os, 'O_NOFOLLOW', 0))
            with os.fdopen(fd, 'ab') as f:
                f.write(appended)
                f.flush()
                os.fsync(f.fileno())
            changed = True
        run([agent, '-c', config, '-T'])
        if agent_user == 'zabbix' and not already_member:
            run(['usermod', '-a', '-G', 'mysql', 'zabbix'])
            added_group = True
            changed = True
        if changed:
            print('Restarting %s to apply changes...' % service, flush=True)
            restart_attempted = True
            run(['systemctl', 'restart', service], timeout=60)
            run(['systemctl', 'is-active', '--quiet', service], timeout=15)
        committed = True
    finally:
        if not committed:
            print('Setup failed; attempting to undo changes made by this run.', file=sys.stderr)
            if added_group:
                p = run(['gpasswd', '-d', 'zabbix', 'mysql'], check=False)
                if p.returncode:
                    print('WARNING: automatic group rollback failed', file=sys.stderr)
            if appended:
                with open(config, 'rb') as f:
                    now = f.read()
                if now == original_config + appended:
                    fd = os.open(config, os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0))
                    with os.fdopen(fd, 'r+b') as f:
                        f.truncate(len(original_config))
                        f.flush()
                        os.fsync(f.fileno())
                else:
                    print('WARNING: config changed concurrently; manual recovery required', file=sys.stderr)
            for path in reversed(created):
                try:
                    os.unlink(path)
                except OSError as exc:
                    print('WARNING: unable to remove %s: %s' % (path, exc), file=sys.stderr)
            if restart_attempted:
                p = run(['systemctl', 'restart', service], timeout=60, check=False)
                if p.returncode:
                    print('WARNING: agent restart after rollback failed', file=sys.stderr)
    print('Agent: %s; config: %s' % (service, config), flush=True)
    print('UserParameter file: %s' % snippet, flush=True)
    group_result = ('already a member' if already_member else 'added') if agent_user == 'zabbix' else 'unchanged (agent user is not zabbix)'
    print('mysql group: %s' % group_result, flush=True)
    checks = [(PHP_KEY, 30), (DB_KEY, 30), ('vfs.dir.size[%s,,,disk,,]' % DATADIR, 90)]
    all_ok = True
    for key, timeout in checks:
        try:
            ok, output = agent_test(agent, config, key, agent_user, timeout)
        except (OSError, subprocess.TimeoutExpired) as exc:
            ok, output = False, str(exc)
        print('%s: %s %s' % (key, 'OK' if ok else 'FAILED', output), flush=True)
        all_ok = all_ok and ok
    if not all_ok:
        print('One or more checks failed. The agent configuration may already be applied; no filesystem modes or database credentials were changed.', file=sys.stderr)
        print('Group membership alone may not grant directory access. Check ACLs, agent timeout and database socket access.', file=sys.stderr)
        return 2
    print('Checks passed. Create Zabbix items separately; this script does not change Zabbix server.', flush=True)
    return 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except (RuntimeError, OSError, KeyError, UnicodeError, subprocess.TimeoutExpired) as exc:
        print('ERROR: %s' % exc, file=sys.stderr)
        sys.exit(1)
