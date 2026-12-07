#!/usr/bin/env bash
# Start PostgreSQL <major> (and PgBouncer in transaction mode) for the database tests in CI, the
# way the gate does, and append the test variables to $GITHUB_ENV.
#
#   scripts/ci/postgresql.sh <15..19> <none|pgbouncer>
#
# The server logs every statement (log_statement = all), so that check_prepared.py can fail on
# a tagged statement prepared on the server.
set -Eeuo pipefail

major="$1" pooler="$2"
bin="/usr/lib/postgresql/$major/bin"
work="${RUNNER_TEMP:-/tmp}/postgresql"
port=5432 bport=6432

sudo apt-get install -y -qq postgresql-common
sudo /usr/share/postgresql-common/pgdg/apt.postgresql.org.sh -y >/dev/null
sudo apt-get install -y -qq "postgresql-$major" pgbouncer
sudo systemctl stop postgresql pgbouncer 2>/dev/null || true

mkdir -p "$work"
"$bin/initdb" -D "$work/data" -U postgres --auth=trust --no-locale -E UTF8 >/dev/null
cat >>"$work/data/postgresql.conf" <<CONF
listen_addresses = '127.0.0.1'
port = $port
unix_socket_directories = ''
max_connections = 400
fsync = off
synchronous_commit = off
log_line_prefix = '@@%m [%p] '
log_statement = 'all'
CONF
"$bin/pg_ctl" -D "$work/data" -l "$work/postgresql.log" -w start >/dev/null
psql -X -h 127.0.0.1 -p "$port" -U postgres -d postgres -Atqc "CREATE ROLE app LOGIN"

printf '"postgres" ""\n"app" ""\n' >"$work/userlist.txt"
cat >"$work/pgbouncer.ini" <<INI
[databases]
* = host=127.0.0.1 port=$port

[pgbouncer]
listen_addr = 127.0.0.1
listen_port = $bport
unix_socket_dir =
auth_type = trust
auth_file = $work/userlist.txt
pool_mode = transaction
max_client_conn = 2000
default_pool_size = 8
max_prepared_statements = 200
server_reset_query =
ignore_startup_parameters = extra_float_digits,options
logfile = $work/pgbouncer.log
pidfile = $work/pgbouncer.pid
INI
pgbouncer -d "$work/pgbouncer.ini"
for _ in $(seq 1 50); do
  psql -X -h 127.0.0.1 -p "$bport" -U postgres -d postgres -Atqc 'SELECT 1' >/dev/null 2>&1 && break
  sleep 0.2
done

admin="postgresql://postgres@127.0.0.1:$port/postgres"
dsn="$admin"
[[ $pooler == pgbouncer ]] && dsn="postgresql://postgres@127.0.0.1:$bport/postgres"
psql -X "$dsn" -Atc 'SELECT version()'
{
  echo "AUDITSTREAM_TEST_ADMIN_DSN=$admin"
  echo "AUDITSTREAM_TEST_DSN=$dsn"
  echo "AUDITSTREAM_TEST_POOLER=$pooler"
  echo "AUDITSTREAM_TEST_PG_MAJOR=$major"
  echo "POSTGRESQL_LOG=$work/postgresql.log"
} >>"${GITHUB_ENV:-/dev/stdout}"
