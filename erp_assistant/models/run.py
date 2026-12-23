import logging
import time
from datetime import timedelta

from psycopg2 import IntegrityError
from psycopg2.extensions import TransactionRollbackError

from odoo import _, api, fields, models
from odoo.exceptions import UserError
from odoo.tools import config

_logger = logging.getLogger(__name__)

ACTIVE_STATES = ("queued", "running")
# A run whose worker has been silent this long is given to another one. It outlasts a
# provider call that times out on all three tries (120 s each). Being wrong costs a
# second model call, never a second write: see ``Lease.lock``.
LEASE = timedelta(minutes=6)
BEAT_SECONDS = 10
# Workers that may die on the same step before the run is given up.
MAX_CRASHES = 3
LOCK_TRIES = 5
# What a run needs to act the same way without the browser.
CONTEXT_KEYS = ("lang", "tz", "allowed_company_ids")


class RunLost(Exception):
    """The run was stopped, deleted or taken over by another worker."""


def time_slice(cron=False):
    """Seconds after which no new step starts. Odoo kills a worker at its time limit, so
    half of it is left for the step under way."""
    limit = config["limit_time_real"]
    if cron and config["limit_time_real_cron"] > 0:
        limit = config["limit_time_real_cron"]
    return (limit or 600) / 2


def _retry(cr, commits, query):
    """Call ``query``, which locks a row, again when a concurrent change makes it fail.
    Safe only while the transaction has written nothing."""
    for attempt in range(1, LOCK_TRIES + 1):
        try:
            return query()
        except TransactionRollbackError:
            if not commits or attempt == LOCK_TRIES:
                raise
            cr.rollback()


class Lease:
    """One worker's hold on a run. Everything the worker saves goes through it.

    ``commits`` is true only when the worker owns its cursor. Without it nothing is
    committed or rolled back here, so tests and ``send_chat_message`` stay one transaction.
    """

    def __init__(self, run, claim, commits):
        self.run = run.sudo()  # Bookkeeping: users can only read runs.
        self.cr = run.env.cr
        self.claim = claim
        self.commits = commits
        self.next_beat = time.monotonic() + BEAT_SECONDS

    def commit(self):
        if self.commits:
            self.cr.commit()
        self.next_beat = time.monotonic() + BEAT_SECONDS

    def rollback(self):
        if self.commits:
            self.cr.rollback()

    def refresh(self):
        """Read settings other workers changed, such as the pause, instead of cached ones."""
        if self.commits:
            self.run.pool.check_signaling()

    def _holds(self):
        def query():
            self.run.flush_model()
            self.cr.execute(
                "SELECT 1 FROM erp_assistant_run WHERE id = %s AND claim = %s AND state = 'running' FOR UPDATE",
                [self.run.id, self.claim], log_exceptions=False,
            )
            return self.cr.fetchone()

        return bool(_retry(self.cr, self.commits, query))

    def lock(self):
        """Start saving: raise ``RunLost`` unless this worker still holds the run, and
        make a stop, a deletion or another worker wait until the commit."""
        if not self._holds():
            raise RunLost()

    def save(self, **vals):
        self.run.write({"heartbeat": self.cr.now(), **vals})
        self.commit()

    def beat(self):
        """Keep the lease during a long model call, and notice a stop."""
        if time.monotonic() >= self.next_beat:
            self.lock()
            self.save()

    def finish(self, state, error=None):
        """End the run, unless it is no longer this worker's."""
        if not self._holds():
            return self.rollback()
        if error:
            self.run.conversation_id._add_message("error", content=error)
        self.save(state=state, tool=False)

    def hand_over(self):
        """Let the scheduler carry on from the last saved step, if the run is still active."""
        if not self._holds():
            return self.rollback()
        self.run._wake_scheduler()
        self.save(state="queued", tool=False)


class ErpAssistantRun(models.Model):
    """A reply being made. It outlives the request that started it: every finished step is
    committed, and the scheduler continues a run whose browser or worker is gone.

    queued -> running -> done | failed | stopped, and running -> queued on a hand-over.
    """

    _name = "erp.assistant.run"
    _description = "ERP Assistant Run"
    _order = "id desc"

    conversation_id = fields.Many2one(
        "erp.assistant.conversation", required=True, readonly=True, index=True, ondelete="cascade"
    )
    user_id = fields.Many2one("res.users", required=True, readonly=True, ondelete="cascade")
    context = fields.Json(readonly=True, help="The user's language, time zone and companies.")
    state = fields.Selection(
        [
            ("queued", "Queued"),
            ("running", "Running"),
            ("done", "Done"),
            ("failed", "Failed"),
            ("stopped", "Stopped"),
        ],
        required=True, readonly=True, index=True,
    )
    tool = fields.Char(readonly=True, help="The tool running now.")
    steps = fields.Integer(readonly=True, help="Finished steps: a model call with its tool results.")
    claim = fields.Integer(readonly=True, help="Grows with each worker that takes the run: an earlier one can't save.")
    crashes = fields.Integer(readonly=True, help="Workers lost since the last finished step.")
    heartbeat = fields.Datetime(readonly=True, help="Last sign of life; when queued, since when.")

    def init(self):
        self.env.cr.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS erp_assistant_run_one_active
            ON erp_assistant_run (conversation_id) WHERE state IN ('queued', 'running')
        """)

    @api.model
    def _start(self, conversation, commits):
        """A run held by the caller. Refused while the conversation has an active one."""
        busy = _("The assistant is still working on this chat. Wait for it to finish, or stop it first.")
        if conversation.run_ids.filtered(lambda run: run.state in ACTIVE_STATES):
            raise UserError(busy)
        try:
            with self.env.cr.savepoint():
                run = self.sudo().create({
                    "conversation_id": conversation.id,
                    "user_id": self.env.uid,
                    "context": {key: self.env.context[key] for key in CONTEXT_KEYS if key in self.env.context},
                    "state": "running",
                    "claim": 1,
                    "heartbeat": self.env.cr.now(),
                })
        except IntegrityError as e:
            raise UserError(busy) from e
        return Lease(run.with_env(self.env), 1, commits)

    @api.model
    def _claim_next(self, commits):
        """Take the run that waited longest: a queued one, or one whose worker is gone."""
        cr = self.env.cr

        def query():
            self.flush_model()
            cr.execute("""
                SELECT id FROM erp_assistant_run
                WHERE state = 'queued'
                   OR (state = 'running' AND heartbeat < (now() AT TIME ZONE 'UTC') - %s)
                ORDER BY heartbeat, id
                LIMIT 1 FOR UPDATE SKIP LOCKED
            """, [LEASE], log_exceptions=False)
            return cr.fetchone()

        row = _retry(cr, commits, query)
        if not row:
            return None
        run = self.browse(row[0])
        claim = run.claim + 1
        crashes = run.crashes + (run.state == "running")
        # Never as root: the run acts with its own user's rights, language and companies.
        env = self.env(user=run.user_id.id, context=run.context or {}, su=False)
        lease = Lease(run.with_env(env), claim, commits)
        lease.save(state="running", claim=claim, crashes=crashes)
        return lease

    @api.model
    def _process_queue(self, commits=False):
        """Work on the waiting runs in turn, a step each, until none is left or time is up."""
        deadline = time.monotonic() + time_slice(cron=True)
        while time.monotonic() < deadline:
            lease = self._claim_next(commits)
            if not lease:
                return
            try:
                for _event in lease.run.conversation_id.sudo(False)._advance(lease):
                    pass
            except Exception:
                # Its lease expires and it is tried again; the other runs go on.
                _logger.exception("ERP Assistant run %s failed", lease.run.id)
                lease.rollback()
        self._wake_scheduler()

    @api.model
    def _cron(self):
        self._process_queue(commits=True)

    @api.model
    def _wake_scheduler(self):
        self.env.ref("erp_assistant.run_cron").sudo()._trigger()
