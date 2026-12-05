"""Optional safeguards for connections carrying replayable session hashes."""
import ipaddress
import re

from sqlalchemy import event


class ProtectedDatabaseUnavailable(RuntimeError):
    pass


def protected_transport(connection, server, client):
    host = connection.engine.url.host
    try:
        local = (host in {"localhost", "127.0.0.1", "::1"}
                 and ipaddress.ip_address(server).is_loopback
                 and ipaddress.ip_address(client).is_loopback)
    except ValueError:
        local = False
    if local:
        return True
    driver = connection.connection.driver_connection
    return (connection.dialect.driver == "psycopg"
            and driver.info.pgconn.ssl_in_use
            and driver.info.get_parameters().get("sslmode") == "verify-full")


def protect_database_parameters(engine):
    """Reject SQL before it is sent if connection safeguards are missing."""
    if engine.dialect.name != "postgresql" or not engine.hide_parameters:
        raise ProtectedDatabaseUnavailable("Protected database requires PostgreSQL and hidden parameters")

    @event.listens_for(engine, "before_cursor_execute")
    def check_parameters(connection, cursor, statement, parameters, context, executemany):
        if not parameters and re.fullmatch(r"ROLLBACK TO SAVEPOINT sa_savepoint_[0-9]+", statement,
                                           flags=re.IGNORECASE):
            return
        with connection.connection.driver_connection.cursor() as probe:
            probe.execute("""select current_setting('log_parameter_max_length'),
                current_setting('log_parameter_max_length_on_error'),
                current_setting('pgaudit.log_parameter',true),
                current_setting('auto_explain.log_parameter_max_length',true),
                inet_server_addr(), inet_client_addr()""")
            normal, error, audit, explain, server, client = probe.fetchone()
        if (normal != "0" or error != "0" or audit not in (None, "off")
                or explain not in (None, "0")
                or not protected_transport(connection, server, client)):
            raise ProtectedDatabaseUnavailable("Database parameter logging or transport is not protected")
