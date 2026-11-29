"""Registry of backup wash machines shared between tour stops."""
from core.errors import DomainError

MACHINE_FIELDS = """
    id,machine_code,sleeve_batch_size,minutes_per_batch,shift_minutes
"""


def add_machine(conn, form, *, seed=False):
    conflict = " ON CONFLICT(machine_code) DO NOTHING" if seed else ""
    row = conn.execute(
        """
        INSERT INTO backup_machines(machine_code,sleeve_batch_size,minutes_per_batch,shift_minutes)
        VALUES (%(machine_code)s,%(sleeve_batch_size)s,%(minutes_per_batch)s,%(shift_minutes)s)
        """ + conflict + " RETURNING " + MACHINE_FIELDS,
        form.model_dump(),
    ).fetchone()
    return row or conn.execute(
        "SELECT " + MACHINE_FIELDS + " FROM backup_machines WHERE machine_code=%s",
        (form.machine_code,),
    ).fetchone()


def machine(conn, machine_id, *, lock=False):
    clause = " FOR UPDATE" if lock else ""
    row = conn.execute(
        "SELECT " + MACHINE_FIELDS + " FROM backup_machines WHERE id=%s" + clause,
        (machine_id,),
    ).fetchone()
    if row is None:
        raise DomainError(404, "Backup machine not found")
    return row


def list_machines(conn):
    return conn.execute("SELECT " + MACHINE_FIELDS + " FROM backup_machines ORDER BY machine_code").fetchall()


def usage(conn, machine_id, target_on, *, lock=False):
    """Whole-basket minutes already occupied on the machine for one wash day."""
    clause = " FOR UPDATE" if lock else ""
    return conn.execute(
        """
        SELECT u.*, m.shift_minutes, m.sleeve_batch_size, m.minutes_per_batch,
               m.shift_minutes - u.used_minutes AS available_minutes
        FROM backup_machine_shift_usage u
        JOIN backup_machines m ON m.id = u.backup_machine_id
        WHERE u.backup_machine_id=%s AND u.target_on=%s
        """ + clause,
        (machine_id, target_on),
    ).fetchone()


def list_usage(conn, machine_id):
    machine(conn, machine_id)
    return conn.execute(
        """
        SELECT target_on, used_minutes,
               shift_minutes, shift_minutes - used_minutes AS available_minutes
        FROM backup_machine_shift_usage u JOIN backup_machines m ON m.id=u.backup_machine_id
        WHERE u.backup_machine_id=%s ORDER BY target_on
        """,
        (machine_id,),
    ).fetchall()


def baskets_for_sleeves(machine_row, sleeves):
    """Whole-basket minutes needed to cover the shared reserve on this machine."""
    if sleeves <= 0:
        return 0
    basket_count = (sleeves + machine_row["sleeve_batch_size"] - 1) // machine_row["sleeve_batch_size"]
    return basket_count * machine_row["minutes_per_batch"]
