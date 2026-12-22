"""Multi-account discovery and the "Combined" aggregate view.

Fidelity transaction-history exports carry no account column (see
``docs/ingest.md``, "Merging overlapping exports"), so the only reliable way to tell two
accounts' trades apart is to keep their files apart on disk. Each immediate
subdirectory of ``data/`` is therefore treated as one account's own files --
its transaction history *and* its Portfolio Positions snapshots -- and gets its
own :class:`~wheel.api.Dashboard`, built purely from what's in that folder.
Loose files sitting directly in ``data/``/``.`` (today's layout) are grouped as
one more, implicit ``"default"`` account, so nothing already in the repo has to
be reorganized.

Combining accounts into a "Combined" view is *not* the same operation as
combining several exports of the *same* account (``wheel.parser.parse_exports``)
-- two accounts independently wheeling the same ticker must not be merged into
one cycle. So :class:`AccountRegistry` builds each account's Dashboard
independently and aggregates their already-built JSON payloads one level up:
cycles/tickers are concatenated and tagged with the account they came from,
day-keyed series (capital, P/L) are summed by date, and portfolio-level ROI/ROC
are recomputed from the combined absolutes -- never averaged from each
account's own percentage, which would weight a small account the same as a
large one (the same principle ``wheel.metrics.portfolio_metrics`` already
applies one level down, going from cycles to the portfolio).

**Folder identity is a convenience, not the ground truth.** Two folders can
describe the very same real account -- e.g. stray files left in ``data/``
root from before an account got its own subfolder, or an upload that landed
in the default bucket while a named account was only selected in the UI, not
via ``X-Account``. Left alone, that would show up as two accounts with the
same name and quietly double-count real money in Combined. So ``refresh()``
groups folders by the account number their *own* Positions snapshot reports
(never by folder name) before building anything, and merges any group with
more than one folder into a single Dashboard -- preferring a named folder's
identity over the default bucket's. A folder with no Positions snapshot yet
has no verifiable identity and is never merged on a guess.

**The reverse case -- one Positions file naming more than one real account --
is handled by auto-discovery, not just a heuristic.** A Fidelity "all
accounts" download lists every linked account's positions in a single CSV --
often many more accounts than there are folders under ``data/``, since not
every account has (or needs) its own transaction-history folder. So
``refresh()`` doesn't stop at one Dashboard per folder: after resolving each
folder's own account number (config or heuristic, as above), it scans every
Positions file found anywhere under ``data/`` for account numbers that no
folder claimed, and gives each of *those* its own positions-only Dashboard
too (no transaction/cycle history -- there's no column to attribute it by --
just Net Worth and holdings). This is what makes "every real account shows up
somewhere" true without requiring a folder per account.

Two knobs in the optional ``data/accounts.json`` shape this (which account tab
and date range the dashboard *opens to* is a separate, machine-managed concern
-- see ``wheel/ui_config.py``'s ``data/config.json``, which remembers whatever
the reader last had selected instead):

* ``"folders"`` -- ``{"<folder>": "<account number>", ...}`` -- names a
  folder's account explicitly instead of leaving it to the "whichever
  snapshot was seen most recently" heuristic, which can pick the wrong
  account when a folder's own Positions file (or the shared "all accounts"
  one) lists several. A configured folder's Dashboard also widens its search
  to *every* discovered Positions file, not just its own folder's -- since a
  folder can have transaction history of its own while its Positions data
  only ever appears in someone else's "all accounts" download.
* ``"ignore"`` -- ``["<account number or name>", ...]`` -- drops an account
  entirely (from its own tab and from Combined), by either its account number
  or its ``Account name`` exactly as Fidelity reports it. For a linked account
  that isn't worth tracking here (e.g. a robo-advisor sleeve), this is the
  only way to hide it, since auto-discovery otherwise surfaces every account
  a Positions file mentions.
* ``"opening_balances"`` -- ``{"<folder>": {"date": "YYYY-MM-DD", "balance":
  <number>}, ...}`` -- a manual starting point for the S&P 500 benchmark
  comparison (``Dashboard._build_benchmark()``), keyed the same way as
  ``"folders"``. That comparison needs two Portfolio Positions snapshots,
  taken on different dates, to have both an opening and a terminal value to
  measure a return between -- an account with only one snapshot on file (the
  common case for a while after first setting this up) can't compute one yet.
  An entry here stands in for the missing earlier snapshot: "the account was
  worth this much on this date" (from your own records -- a statement, a
  memory, whatever you trust), letting the comparison run against one real
  snapshot instead of two. It's also honored ahead of a real snapshot when
  its date is *earlier* than the earliest one on file, stretching the
  comparison window further back than your Positions export history alone
  would allow. Never used for anything but the benchmark comparison --
  Total value, Capital deployed, and every other current-state figure still
  come only from real, itemized Positions data. A folder may also list
  several dated values, ``[{"date": ..., "balance": ...}, ...]``: the
  whole-account return over a selected date range needs the account's value on
  that range's first day, e.g. the Dec 31 statement for a calendar year.

See :func:`load_account_config` and :class:`AccountConfig`. Whichever way an
account number is resolved, ``Dashboard.__init__``'s ``account_number``
argument does the actual filtering: rows for any other account found in the
same physical file(s) are dropped (with a warning), never blended in.

**A multi-account *transaction-history* export -- e.g. Fidelity's
"Accounts_History.csv" download -- is a different problem, not yet solved,
and is deliberately kept out of import rather than parsed wrong.** Unlike
Positions, ``History_for_Account_*.csv`` never carries an account column, and
this combined download's other column names don't match this parser's
expected header either (``Amount`` vs. ``Amount ($)``, etc.), so importing it
would silently zero out every dollar amount. ``wheel.api.looks_like_export``
excludes it outright (see ``looks_like_multi_account_export``), and
``refresh()`` scans for it anyway just to warn that it was seen and skipped,
rather than have it vanish with no explanation.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from dataclasses import dataclass, field
from datetime import date
from typing import TYPE_CHECKING, Any, Sequence

from wheel import assignment as assignment_mod
from wheel import benchmark as bm
from wheel import cashflow as cf
from wheel import creditspreads
from wheel import expiration as expiration_mod
from wheel import marketdata
from wheel import pnlhistory
from wheel import taxes as taxes_mod
from wheel import workflow as workflow_mod
from wheel.closed_lots import (
    ClosedLot,
    ClosedLotsFormatError,
    discover_closed_lots,
    parse_closed_lots,
    realized_by_underlying,
)
from wheel.api import (
    BENCHMARK_TICKERS,
    Dashboard,
    Filters,
    LiveQuoteBatch,
    build_cycles,
    csp_candidate_row,
    discover_exports,
    discover_multi_account_exports,
    is_csp_history_winner,
    merge_csp_history,
    open_wheel_pl_rows,
    prefetch_option_chains,
    sector_exposure,
    wheel_target_gap_pct,
)
from wheel.insights import portfolio_insights
from wheel.metrics import (
    day_intervals_from_iso,
    merge_day_intervals,
    open_day_count,
    roi_and_annualized,
    time_weighted_average,
    total_position_pl,
    weekly_ppd_series,
)
from wheel.paths import DATA_DIR
from wheel.positions import discover_position_snapshots, latest_snapshot, latest_snapshot_per_account, load_snapshots

if TYPE_CHECKING:  # pragma: no cover
    pass

DEFAULT_ACCOUNT_ID = "default"
# The Combined-aggregate-view sentinel -- a real account id or number can
# never equal this (see _unique_account_id/build() below), the same
# reservation DEFAULT_ACCOUNT_ID already gets. A single shared constant
# rather than the raw string repeated at every comparison site (here, in
# wheel/serve.py, and in wheel/static/app.js) so a typo'd comparison fails
# fast (NameError/ReferenceError) instead of silently falling through to
# per-account lookup.
COMBINED_ACCOUNT_ID = "combined"
ACCOUNT_CONFIG_FILENAME = "accounts.json"


@dataclass(frozen=True)
class AccountDir:
    """One account's own directory and the files discovered in it."""

    id: str
    path: str
    history_paths: list[str] = field(default_factory=list)
    position_paths: list[str] = field(default_factory=list)


def discover_account_dirs(
    base_dir: str = DATA_DIR, extra_dirs: Sequence[str] = (".",)
) -> list[AccountDir]:
    """Every account: the implicit default bucket, plus one per subfolder.

    Discovery within each directory is non-recursive -- a subfolder of ``data/``
    is scanned for its own files only, never into further nesting, so accounts
    can't accidentally absorb each other's files.
    """
    default_dirs = [directory for directory in (base_dir, *extra_dirs) if os.path.isdir(directory)]
    dirs = [
        AccountDir(
            id=DEFAULT_ACCOUNT_ID,
            path=base_dir,
            history_paths=discover_exports(default_dirs) if default_dirs else [],
            position_paths=discover_position_snapshots(default_dirs) if default_dirs else [],
        )
    ]

    if os.path.isdir(base_dir):
        for entry in sorted(os.listdir(base_dir)):
            path = os.path.join(base_dir, entry)
            if not os.path.isdir(path):
                continue
            history_paths = discover_exports([path])
            position_paths = discover_position_snapshots([path])
            if not history_paths and not position_paths:
                continue
            dirs.append(
                AccountDir(id=entry, path=path, history_paths=history_paths, position_paths=position_paths)
            )

    return dirs


def _lookup_ci(mapping: dict[str, Any], key: str) -> Any | None:
    """``mapping[key]``, matched case-insensitively -- exact match first (the
    common case, and the only one that's O(1)), then a lowercase-key scan.

    Shared by every case-insensitive config lookup in this module (folder
    names, and account ids that may equally be folder names) rather than each
    re-implementing the same "Windows treats filenames case-insensitively"
    exact-then-scan fallback by hand.
    """
    if key in mapping:
        return mapping[key]
    key_lower = key.lower()
    for candidate, value in mapping.items():
        if candidate.lower() == key_lower:
            return value
    return None


@dataclass(frozen=True)
class AccountConfig:
    """Parsed ``data/accounts.json``. Every field is optional and defaults empty."""

    folders: dict[str, str] = field(default_factory=dict)  # folder id -> account number
    ignore: list[str] = field(default_factory=list)  # account number or "Account name", verbatim
    opening_balances: dict[str, tuple[date, float]] = field(default_factory=dict)  # folder id -> earliest (date, balance)
    # folder id -> every (date, balance) typed for it, oldest first
    account_balances: dict[str, tuple[tuple[date, float], ...]] = field(default_factory=dict)

    def folder_account(self, folder_id: str) -> str | None:
        """``folders[folder_id]``, matched case-insensitively.

        ``data/<folder>/`` names are whatever casing the OS happened to
        create, and Windows (unlike the dict lookup this wraps) treats
        filenames case-insensitively -- a config entry like ``"JOINT"``
        should still find an actual folder named ``Joint`` rather than
        silently failing to match.
        """
        return _lookup_ci(self.folders, folder_id)

    def opening_balance(self, folder_id: str) -> tuple[date, float] | None:
        """``opening_balances[folder_id]``, matched case-insensitively -- see
        :meth:`folder_account` for why case-insensitive matching matters here.
        """
        return _lookup_ci(self.opening_balances, folder_id)


def _parse_dated_balance(item: Any) -> tuple[tuple[date, float] | None, str | None]:
    """``((date, balance), None)`` from one accounts.json entry, or ``(None, what's wrong)``."""
    if not isinstance(item, dict):
        return None, "must be an object with 'date' and 'balance'"
    day: date | None = None
    if isinstance(item.get("date"), str):
        try:
            day = date.fromisoformat(item["date"].strip())
        except ValueError:
            day = None
    balance = item.get("balance")
    if day is None or not isinstance(balance, (int, float)) or isinstance(balance, bool):
        return None, "needs a 'date' in YYYY-MM-DD form and a numeric 'balance'"
    return (day, float(balance)), None


def load_account_config(base_dir: str) -> tuple[AccountConfig, list[str]]:
    """``data/accounts.json``, if present -- see the module docstring for the shape.

    Optional and purely additive: with no config file (the common case),
    every folder's account number is still inferred from its own Positions
    snapshot exactly as before (:func:`_resolve_account_number`'s heuristic),
    and no account is ever hidden. A malformed file is ignored (with a
    warning) rather than raised -- a typo in an optional config file should
    never take the whole dashboard down.
    """
    path = os.path.join(base_dir, ACCOUNT_CONFIG_FILENAME)
    if not os.path.isfile(path):
        return AccountConfig(), []
    try:
        with open(path, "r", encoding="utf-8") as handle:
            raw = json.load(handle)
    except (OSError, ValueError) as error:
        return AccountConfig(), [f"{ACCOUNT_CONFIG_FILENAME}: could not read ({error}); ignoring"]
    if not isinstance(raw, dict):
        return AccountConfig(), [f"{ACCOUNT_CONFIG_FILENAME}: expected a JSON object; ignoring"]

    warnings: list[str] = []

    folders_raw = raw.get("folders", {})
    folders: dict[str, str] = {}
    if isinstance(folders_raw, dict):
        for folder, number in folders_raw.items():
            if not isinstance(folder, str) or not isinstance(number, (str, int)) or isinstance(number, bool):
                warnings.append(f"{ACCOUNT_CONFIG_FILENAME}: skipped invalid folders entry {folder!r}: {number!r}")
                continue
            folders[folder] = str(number).strip()
    elif "folders" in raw:
        warnings.append(
            f"{ACCOUNT_CONFIG_FILENAME}: 'folders' must pair each folder name with an account "
            "number; this entry was ignored"
        )

    ignore_raw = raw.get("ignore", [])
    ignore: list[str] = []
    if isinstance(ignore_raw, list):
        for entry in ignore_raw:
            if isinstance(entry, str) and entry.strip():
                ignore.append(entry.strip())
            else:
                warnings.append(f"{ACCOUNT_CONFIG_FILENAME}: skipped invalid ignore entry {entry!r}")
    elif "ignore" in raw:
        warnings.append(f"{ACCOUNT_CONFIG_FILENAME}: 'ignore' must be a list of account numbers/names; ignoring")

    opening_balances_raw = raw.get("opening_balances", {})
    account_balances: dict[str, tuple[tuple[date, float], ...]] = {}
    if isinstance(opening_balances_raw, dict):
        for folder, entry in opening_balances_raw.items():
            if not isinstance(folder, str):
                warnings.append(f"{ACCOUNT_CONFIG_FILENAME}: skipped invalid opening_balances entry {folder!r}")
                continue
            dated: dict[date, float] = {}
            for item in entry if isinstance(entry, list) else [entry]:
                balance, problem = _parse_dated_balance(item)
                if balance is None:
                    warnings.append(f"{ACCOUNT_CONFIG_FILENAME}: opening_balances['{folder}'] {problem}; ignoring")
                else:
                    dated[balance[0]] = balance[1]
            if dated:
                account_balances[folder] = tuple(sorted(dated.items()))
    elif "opening_balances" in raw:
        warnings.append(
            f"{ACCOUNT_CONFIG_FILENAME}: 'opening_balances' must pair each folder name with a "
            "date and a balance; this entry was ignored"
        )

    # default_account / default_range moved to data/config.json long ago; a
    # leftover copy here changes nothing, so it isn't worth a notice.
    unknown_keys = set(raw) - {"folders", "ignore", "opening_balances", "default_account", "default_range"}
    if unknown_keys:
        message = f"{ACCOUNT_CONFIG_FILENAME}: ignoring unknown key(s) {', '.join(sorted(unknown_keys))}"
        warnings.append(message)

    return (
        AccountConfig(
            folders=folders,
            ignore=ignore,
            opening_balances={folder: balances[0] for folder, balances in account_balances.items()},
            account_balances=account_balances,
        ),
        warnings,
    )


def _is_ignored(account_number: str | None, account_name: str | None, ignore: Sequence[str]) -> bool:
    """Does ``ignore`` (raw ``data/accounts.json`` entries) name this account?

    Matched against the account number exactly, or the account name
    case-insensitively -- Fidelity's ``Account name`` column is what a user
    can actually see and copy, so name matching has to tolerate casing they
    didn't think to preserve.
    """
    name_key = account_name.strip().lower() if account_name else None
    for entry in ignore:
        if entry == account_number:
            return True
        if name_key is not None and entry.lower() == name_key:
            return True
    return False


_SLUG_RE = re.compile(r"[^a-z0-9]+")


def _slugify(text: str) -> str:
    slug = _SLUG_RE.sub("-", text.strip().lower()).strip("-")
    return slug or "account"


def _reserved_account_id(candidate: str) -> bool:
    """Is ``candidate`` a sentinel that a real account id must never equal?

    ``DEFAULT_ACCOUNT_ID`` is matched exactly (it is always lowercase and
    generated, never user-typed); ``COMBINED_ACCOUNT_ID`` is matched
    case-insensitively, the same casing tolerance ``build()`` itself applies
    when routing a request to the aggregate view -- a folder or auto-discovered
    account named ``Combined``/``COMBINED`` would otherwise be silently
    unreachable on its own tab forever.
    """
    return candidate == DEFAULT_ACCOUNT_ID or candidate.lower() == COMBINED_ACCOUNT_ID


def _unique_account_id(base: str, taken: dict) -> str:
    """``base``, or ``base-2``/``base-3``/... if it collides with an existing
    account id or a reserved sentinel (``"default"``, ``"combined"``).

    For auto-discovered, positions-only accounts (a Positions file naming a
    real account with no folder of its own -- see ``AccountRegistry.refresh``)
    slugified straight from the account's own name/number, so either sentinel
    is a genuine, if rare, possible collision -- unlike a folder's own id
    (:func:`_unique_folder_account_id`), which is allowed to legitimately
    equal ``"default"``.
    """
    if not _reserved_account_id(base) and base not in taken:
        return base
    n = 2
    candidate = f"{base}-{n}"
    while candidate in taken or _reserved_account_id(candidate):
        n += 1
        candidate = f"{base}-{n}"
    return candidate


def _unique_folder_account_id(base: str, taken: dict) -> str:
    """``base`` (a folder id), or ``base-2``/``base-3``/... if it collides
    with the reserved ``COMBINED_ACCOUNT_ID`` sentinel or an account already
    registered under that id.

    Unlike :func:`_unique_account_id`, a folder id is allowed to equal
    ``DEFAULT_ACCOUNT_ID`` unchanged -- that's the implicit default bucket's
    own, legitimate identity (``discover_account_dirs`` always creates one
    ``AccountDir`` with exactly that id), not a collision to rename away from.
    """
    if base.lower() != COMBINED_ACCOUNT_ID and base not in taken:
        return base
    n = 2
    candidate = f"{base}-{n}"
    while candidate in taken or candidate.lower() == COMBINED_ACCOUNT_ID:
        n += 1
        candidate = f"{base}-{n}"
    return candidate


def _dashboard_account_name(dashboard: Dashboard) -> str | None:
    if not dashboard.snapshots:
        return None
    latest = latest_snapshot(dashboard.snapshots)
    return latest.account_name if latest else None


def _resolve_account_number(account_dir: AccountDir, configured_number: str | None = None) -> str | None:
    """The real brokerage account number an ``AccountDir`` reports, if knowable.

    Folder identity (the folder name) is a convenience, not the ground truth --
    the ground truth is whatever a folder's own Positions snapshot says, unless
    ``data/accounts.json`` names this folder's account explicitly, which wins
    outright (see :func:`load_account_config`). A folder with no Positions file
    and no config entry has no verifiable identity and is treated as
    unresolved, never guessed at.
    """
    if configured_number:
        return configured_number
    if not account_dir.position_paths:
        return None
    try:
        snapshots, _ = load_snapshots(account_dir.position_paths)
    except Exception:
        return None
    latest = latest_snapshot(snapshots)
    return latest.account_number if latest else None


class AccountRegistry:
    """Discovers account folders and answers per-account or Combined queries."""

    def __init__(self, base_dir: str = DATA_DIR, extra_dirs: Sequence[str] = (".",)):
        self.base_dir = base_dir
        self.extra_dirs = tuple(extra_dirs)
        self._lock = threading.Lock()
        self._prefetch_lock = threading.Lock()
        self._default_dashboard: Dashboard | None = None  # overridden by serve.py's uploader
        self._accounts: dict[str, Dashboard] = {}
        self._build_warnings: list[str] = []
        self._stamp: tuple | None = None
        self._scan_dirs: tuple[str, ...] = ()
        self.refresh()

    def set_default_dashboard(self, dashboard: Dashboard) -> None:
        """Let an externally managed Dashboard (e.g. one with upload/select
        support) own the ``"default"`` account instead of a freshly discovered one.

        A no-op when it's the same instance as last time (the common case,
        since ``DashboardState.get()`` itself only rebuilds on a file-mtime
        change), so this can be called on every request without forcing a
        rebuild of every other account each time.
        """
        with self._lock:
            if dashboard is self._default_dashboard:
                return
            self._default_dashboard = dashboard
        self.refresh(force=True)

    def _subfolder_fingerprint(self) -> tuple:
        """mtimes of every subfolder account's own CSV files, plus
        ``accounts.json``'s own mtime so editing the config alone (no CSV
        touched) still triggers a rebuild -- the default account's own
        staleness is handled by whatever supplies it via
        :meth:`set_default_dashboard`, not by this fingerprint.

        Deliberately cheap: every ``.csv``'s own name and mtime, from a plain
        directory listing -- never opened, so computing this fingerprint
        never re-runs the header-sniffing ``discover_exports()``/
        ``discover_position_snapshots()`` do (open + read the first 4KB of
        every candidate file), on every single request via ``refresh()``,
        just to answer "has anything changed since last time." That real,
        header-based discovery still runs, exactly once, on the "yes,
        something changed" branch below (``discover_account_dirs``) -- this
        fingerprint's only job is deciding whether that's needed at all.
        """
        parts = []
        if os.path.isdir(self.base_dir):
            for entry in sorted(os.listdir(self.base_dir)):
                path = os.path.join(self.base_dir, entry)
                if not os.path.isdir(path):
                    continue
                try:
                    files = sorted(name for name in os.listdir(path) if name.lower().endswith(".csv"))
                    parts.append(
                        (entry, tuple((name, os.path.getmtime(os.path.join(path, name))) for name in files))
                    )
                except OSError:
                    parts.append((entry, ()))
        config_path = os.path.join(self.base_dir, ACCOUNT_CONFIG_FILENAME)
        config_stamp = os.path.getmtime(config_path) if os.path.isfile(config_path) else None
        return (tuple(parts), config_stamp)

    def refresh(self, force: bool = False) -> None:
        with self._lock:
            stamp = self._subfolder_fingerprint()
            if not force and self._accounts and stamp == self._stamp:
                return

            account_dirs = discover_account_dirs(self.base_dir, self.extra_dirs)
            config, config_warnings = load_account_config(self.base_dir)
            all_position_paths = sorted({path for account_dir in account_dirs for path in account_dir.position_paths})

            accounts: dict[str, Dashboard] = {}
            warnings: list[str] = list(config_warnings)
            claimed_numbers: set[str] = set()

            # The externally managed "default" dashboard (serve.py's uploader,
            # via set_default_dashboard) owns that folder's identity outright
            # when present, and is handled once, up front -- never through the
            # number-based merge loop below, whose merge branch rebuilds a
            # fresh Dashboard from the union of every matching folder's files.
            # Running "default" through that when a live dashboard exists
            # would silently discard whatever upload/select state exists only
            # in memory (e.g. files chosen but not yet reflected on disk in
            # exactly the shape the merge expects) the moment its account
            # number happens to also match another folder's.
            default_dir = next((d for d in account_dirs if d.id == DEFAULT_ACCOUNT_ID), None)
            grouping_dirs = account_dirs
            if default_dir is not None and self._default_dashboard is not None:
                grouping_dirs = [d for d in account_dirs if d.id != DEFAULT_ACCOUNT_ID]
                default_number = _resolve_account_number(default_dir, config.folder_account(DEFAULT_ACCOUNT_ID))
                # A number resolved from nothing but a loose, shared "all
                # accounts" Positions file (no transaction history of its
                # own -- self._default_dashboard.csv_paths is empty) is weak
                # evidence: it just means some account's row in that shared
                # file happened to have the latest `as_of` timestamp, not
                # that this really is the default bucket's account. If a
                # real folder independently resolves to the same number,
                # that folder's own dedicated history must win -- otherwise
                # the empty default's claim silently drops the folder's
                # whole transaction history in the "already covered" branch
                # below instead of merging with or deferring to it.
                default_redundant = False
                if default_number and not self._default_dashboard.csv_paths:
                    other_numbers = {
                        _resolve_account_number(d, config.folder_account(d.id)) for d in grouping_dirs
                    }
                    if default_number in other_numbers:
                        # The colliding folder wins the number (see comment
                        # above); a history-less default now has nothing of
                        # its own to contribute for this account, since that
                        # folder's Dashboard -- resolved via a configured
                        # number -- already widens its own search to every
                        # Positions file on disk (see `position_paths =
                        # all_position_paths if configured_number else ...`
                        # below). Registering "default" here too would just
                        # report that same folder's net worth a second time
                        # under a different id, double-counting it in
                        # Combined -- so it's dropped rather than kept as a
                        # harmless-looking duplicate.
                        default_number = None
                        default_redundant = True
                if default_number:
                    claimed_numbers.add(default_number)
                # A 'folders'/'opening_balances' entry for "default" has no
                # effect while a live dashboard owns it (that Dashboard was
                # already built by DashboardState, with no knowledge of this
                # config) -- surfaced as a warning rather than a silent no-op.
                if config.folder_account(DEFAULT_ACCOUNT_ID) or config.opening_balance(DEFAULT_ACCOUNT_ID):
                    warnings.append(
                        f"{ACCOUNT_CONFIG_FILENAME}: 'folders'/'opening_balances' entries for the "
                        "'default' account have no effect while an uploaded or selected dataset is "
                        "active for it"
                    )
                if not default_redundant and not (
                    default_number
                    and _is_ignored(default_number, _dashboard_account_name(self._default_dashboard), config.ignore)
                ):
                    accounts[DEFAULT_ACCOUNT_ID] = self._default_dashboard

            # Two folders can describe the SAME real brokerage account -- most
            # often stray files left in data/ root from before an account got
            # its own data/<account>/ folder (or an upload that landed in the
            # default bucket while a named account was only selected in the
            # UI). Group folders by the account number their own Positions
            # snapshot reports (data/accounts.json's "folders" wins over the
            # heuristic when a folder is named there), so that case collapses
            # into one account instead of silently double-counting real money
            # in Combined. A folder with no Positions snapshot yet has no
            # verifiable identity and stands alone, keyed by its own folder id.
            groups: dict[str, list[AccountDir]] = {}
            for account_dir in grouping_dirs:
                number = _resolve_account_number(account_dir, config.folder_account(account_dir.id))
                key = f"#{number}" if number else f"@{account_dir.id}"
                groups.setdefault(key, []).append(account_dir)

            # A multi-account export (e.g. an "Accounts_History.csv" download)
            # is deliberately excluded from discover_exports/looks_like_export
            # -- see wheel.api.looks_like_multi_account_export -- rather than
            # parsed with every dollar amount silently zeroed out. Surface
            # that exclusion here so it doesn't just vanish with no
            # explanation of why it was never imported.
            scan_dirs = sorted({account_dir.path for account_dir in account_dirs} | {d for d in self.extra_dirs if os.path.isdir(d)})
            self._scan_dirs = tuple(scan_dirs)
            for path in discover_multi_account_exports(scan_dirs):
                warnings.append(
                    f"{os.path.basename(path)}: looks like Fidelity's multi-account transaction history "
                    "export, with separate 'Account' and 'Account Number' columns. That format is not "
                    "supported yet, so this file was not loaded."
                )

            for key, dirs in groups.items():
                resolved_number = key[1:] if key.startswith("#") else None
                if resolved_number and resolved_number in claimed_numbers:
                    # Already covered by the live "default" dashboard set aside
                    # above -- registering this folder separately too would
                    # double-count the same real account in Combined, exactly
                    # what the merge logic just below exists to prevent.
                    ids = sorted(d.id for d in dirs)
                    warnings.append(
                        f"account {resolved_number} in {', '.join(ids)} is already covered by the "
                        "active 'default' dataset, so it was not added a second time; counting it "
                        "twice would double its figures in the Combined view"
                    )
                    continue

                if len(dirs) == 1:
                    account_dir = dirs[0]
                else:
                    # A real account number resolved for more than one folder.
                    # Merge them into a single Dashboard, preferring a named
                    # (non-default) folder's identity over the default bucket's.
                    named = sorted((d for d in dirs if d.id != DEFAULT_ACCOUNT_ID), key=lambda d: d.id)
                    primary = named[0] if named else dirs[0]
                    account_dir = AccountDir(
                        id=primary.id,
                        path=primary.path,
                        history_paths=sorted({path for d in dirs for path in d.history_paths}),
                        position_paths=sorted({path for d in dirs for path in d.position_paths}),
                    )
                    other_ids = sorted(d.id for d in dirs if d.id != primary.id)
                    warnings.append(
                        f"account {key[1:]} appears in both '{primary.id}' and {', '.join(other_ids)}, so "
                        f"they were merged into '{primary.id}' rather than counted twice in the Combined view"
                    )

                configured_number = config.folder_account(account_dir.id)
                # A configured folder's own Positions data may live only in a
                # shared/"all accounts" download rather than a file inside its
                # own folder -- widen the search to every Positions file found
                # anywhere, trusting the account_number filter below to keep
                # only this folder's own rows out of whatever it finds.
                position_paths = all_position_paths if configured_number else account_dir.position_paths

                if not account_dir.history_paths and not position_paths:
                    continue
                try:
                    dashboard = Dashboard(
                        account_dir.history_paths,
                        position_paths=position_paths,
                        account_number=resolved_number,
                        opening_balance=config.opening_balance(account_dir.id),
                        account_balances=_lookup_ci(config.account_balances, account_dir.id) or (),
                    )
                except ValueError as error:
                    warnings.append(f"account '{account_dir.id}': {error}")
                    continue

                # A folder can be named "combined" -- disambiguate rather than
                # register an account under a reserved id that build() would
                # silently route to the aggregate view forever.
                account_id = _unique_folder_account_id(account_dir.id, accounts)
                if account_id != account_dir.id:
                    warnings.append(
                        f"account '{account_dir.id}' uses a name the app reserves for itself, so it "
                        f"was registered as '{account_id}' instead"
                    )
                if resolved_number:
                    claimed_numbers.add(resolved_number)
                if _is_ignored(resolved_number, _dashboard_account_name(dashboard), config.ignore):
                    continue
                accounts[account_id] = dashboard

            # Every OTHER real account any Positions file mentions, with no
            # folder of its own -- e.g. a linked account that only ever shows
            # up in a shared "all accounts" download. Each gets its own
            # positions-only Dashboard (no transaction/cycle history -- there's
            # no column to attribute it by), scoped down to just its own rows
            # the same way a configured folder's is.
            if all_position_paths:
                try:
                    # Warnings from this scan (e.g. a duplicate snapshot) are
                    # dropped here, not appended to the registry's own -- each
                    # account discovered below builds its own Dashboard from
                    # the same files and surfaces them itself; this scan only
                    # exists to enumerate account numbers.
                    all_snapshots, _ = load_snapshots(all_position_paths)
                except Exception as error:
                    all_snapshots = []
                    warnings.append(f"could not scan Positions files for additional accounts: {error}")

                for account_number, snapshot in sorted(latest_snapshot_per_account(all_snapshots).items()):
                    if account_number in claimed_numbers:
                        continue
                    account_id = _unique_account_id(_slugify(snapshot.account_name or account_number), accounts)
                    if _is_ignored(account_number, snapshot.account_name, config.ignore):
                        continue
                    try:
                        accounts[account_id] = Dashboard(
                            [], position_paths=all_position_paths, account_number=account_number
                        )
                    except ValueError as error:
                        warnings.append(f"account '{account_id}': {error}")

            known_ids = {account_id.lower() for account_id in accounts} | {d.id.lower() for d in account_dirs}
            for folder in config.opening_balances:
                if folder.lower() not in known_ids:
                    warnings.append(
                        f"{ACCOUNT_CONFIG_FILENAME}: the opening balance for '{folder}' is not used, because no "
                        "account folder has that name"
                    )

            self._accounts = accounts
            self._build_warnings = warnings
            self._stamp = stamp

    # ---- accessors ----

    def get(self, account_id: str) -> Dashboard:
        if account_id not in self._accounts:
            raise KeyError(account_id)
        return self._accounts[account_id]

    def list_accounts(self) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for account_id, dashboard in self._accounts.items():
            account_number = account_name = None
            latest = latest_snapshot(dashboard.snapshots)
            if latest is not None:
                account_number, account_name = latest.account_number, latest.account_name
            last_date = dashboard.last_date
            label = account_name or ("Combined default" if account_id == DEFAULT_ACCOUNT_ID else account_id)
            rows.append(
                {
                    "id": account_id,
                    "label": label,
                    "account_number": account_number,
                    "account_name": account_name,
                    "transactions": len(dashboard.transactions),
                    "data_last_date": last_date.isoformat() if last_date else None,
                    "has_positions": bool(dashboard.snapshots),
                    "warnings": list(dashboard.position_warnings),
                }
            )
        rows.sort(key=lambda row: (row["id"] != DEFAULT_ACCOUNT_ID, row["label"]))
        return rows

    def _prefetch_market_data(self) -> None:
        """Fetch one price refresh's live data for every account at once.

        Every view reads every account (Combined builds them all; one account's
        view reads the others' CSP candidates), so each account fetching its own
        quotes one after another cost about 2 s per refresh for what a single
        batched request answers. Concurrent requests wait on the lock and then
        find the prices fresh, so one refresh still fetches once.
        """
        with self._prefetch_lock:
            dashboards = list(self._accounts.values())
            if not any(dashboard.live_prices_expired() for dashboard in dashboards):
                return
            quoted_at = time.monotonic()
            tickers = sorted(
                {ticker for dashboard in dashboards for ticker in dashboard.live_quote_tickers()}
                | set(BENCHMARK_TICKERS)
            )
            prices, warnings = marketdata.get_last_prices(tickers)
            batch = LiveQuoteBatch({ticker: prices.get(ticker) for ticker in tickers}, tuple(warnings), quoted_at)
            for dashboard in dashboards:
                dashboard.adopt_quote_batch(batch)
            prefetch_option_chains()

    def build(self, account_id: str | None, filters: Filters | None = None) -> dict[str, Any]:
        self._prefetch_market_data()
        combined = not account_id or account_id.lower() == COMBINED_ACCOUNT_ID
        if combined:
            payload = self._build_combined(filters)
        else:
            payload = self.get(account_id).build(filters)
            payload["meta"] = {
                **payload["meta"],
                "account_id": account_id,
                "settings_warnings": list(self._build_warnings),
            }
        payload["realized_gains"] = self._realized_gains(None if combined else account_id)
        if combined:
            return payload

        # CSP candidates are a shopping list, not a record of this account:
        # widen it to every ticker wheeled *anywhere* in the book, re-scored on
        # the pooled history but against THIS account's own sector exposure.
        # The frontend still sizes each row against this account's free cash,
        # so a name only ever traded elsewhere shows up here exactly when this
        # account could actually write the put.
        if len(self._accounts) > 1:
            # Only the filter-independent candidate inputs are read from the
            # other accounts, so they are not rebuilt in full (filtered P&L,
            # capital series...) just to be discarded.
            others = {
                aid: (payload if aid == account_id else dash.csp_candidate_inputs())
                for aid, dash in self._accounts.items()
            }
            own_exposure = sector_exposure((payload.get("trade_log") or {}).get("wheels", []))
            payload["csp_candidates"] = _combine_csp_candidates(others, own_exposure)
            # Candidates traded only in another account read their CSP TO
            # ENTER from the other accounts' merged map. This account's own
            # entries always win: its Wheel price targets and Open positions
            # Gap to Target were computed against them, so swapping one in
            # from another account's build would make the two disagree.
            payload["csp_to_enter"] = {
                **_combine_csp_to_enter(
                    [other.get("csp_to_enter") for aid, other in others.items() if aid != account_id]
                ),
                **(payload.get("csp_to_enter") or {}),
            }
            payload["support_risk"] = {
                **_combine_support_risk([other.get("support_risk") for aid, other in others.items() if aid != account_id]),
                **(payload.get("support_risk") or {}),
            }

        return payload

    def build_credit_spreads(
        self,
        account_id: str | None,
        settings: creditspreads.SpreadSettings,
        filters: Filters | None = None,
        *,
        check: creditspreads.SpreadCheck | None = None,
        check_error: str | None = None,
        settings_warnings: Sequence[str] = (),
    ) -> dict[str, Any]:
        """The Credit Spreads tab for one account, or Combined: every
        account's spreads (each row naming its account) and the sum of every
        account's latest Positions total value for sizing. The scan is per
        ticker, not per account, so Combined runs it once. Raises
        ``KeyError`` for an unknown account, like :meth:`build`."""
        options = dict(filters=filters, check=check, check_error=check_error, settings_warnings=settings_warnings)
        combined = not account_id or account_id.lower() == COMBINED_ACCOUNT_ID
        if not combined:
            return self.get(account_id).build_credit_spreads(settings, **options)
        if not self._accounts:
            raise ValueError("no accounts discovered under " + self.base_dir)

        positions, equity = self.credit_spread_book(account_id)
        market = next(iter(self._accounts.values()))
        return market.build_credit_spreads(settings, positions=positions, equity=equity, **options)

    def credit_spread_book(
        self, account_id: str | None
    ) -> tuple[list[creditspreads.SpreadPosition], tuple[float | None, str]]:
        """``(positions, (account value, where it came from))`` for one
        account, or for Combined: every account's spreads (each naming its
        account) and the sum of every latest Positions total value. Raises
        ``KeyError`` for an unknown account, like :meth:`build`."""
        combined = not account_id or account_id.lower() == COMBINED_ACCOUNT_ID
        if not combined:
            dashboard = self.get(account_id)
            return dashboard.credit_spread_positions(), dashboard.account_equity()
        labels = {row["id"]: row["label"] for row in self.list_accounts()}
        positions = [
            position
            for aid, dashboard in self._accounts.items()
            for position in dashboard.credit_spread_positions(account_id=aid, account_label=labels.get(aid, aid))
        ]
        values = [value for value, _ in (d.account_equity() for d in self._accounts.values()) if value]
        equity = (
            (sum(values), f"Sum of the latest Positions total value across {len(values)} account(s)")
            if values
            else (None, "No Positions export loaded, so trades can't be sized to your account.")
        )
        return positions, equity

    def _realized_gains(self, account_id: str | None) -> dict[str, Any] | None:
        """Cross-check the wheel engine's option P/L against any Fidelity
        closed-lots export found loose in ``.`` / ``data/``. ``None`` when none
        is present, or when this account is not the one the export covers.

        A closed-lots export is one account's period report. For each file the
        owning account is recovered by best fit (``taxes.best_fit_account``),
        then that account's engine option P/L -- built over its full history and
        measured the way the export measures it (``taxes.comparable_option_pl``:
        windowed by disposition date, assignment excluded) -- is what the file
        is reconciled against. ``account_id=None`` (the combined view) shows
        every file; a single-account view shows only the files that belong to
        it.
        """
        paths = discover_closed_lots(self._scan_dirs)
        if not paths:
            return None
        files: list[list[ClosedLot]] = []
        for path in paths:
            try:
                lots = parse_closed_lots(path).lots
            except ClosedLotsFormatError:
                continue
            if lots:
                files.append(lots)
        if not files:
            return None

        engine_option_pl: dict[str, float | None] = {}
        shown_lots: list[ClosedLot] = []
        for lots in files:
            start, end = taxes_mod.disposition_window(lots)
            per_account = {
                aid: taxes_mod.comparable_option_pl(
                    build_cycles(
                        [t for t in dash.transactions if end is None or t.event_date <= end]
                    )[0],
                    start,
                    end,
                )
                for aid, dash in self._accounts.items()
            }
            owner = taxes_mod.best_fit_account(per_account, lots)
            if owner is None or (account_id is not None and account_id != owner):
                continue
            shown_lots.extend(lots)
            for ticker in realized_by_underlying(lots):
                engine_option_pl[ticker] = per_account[owner].get(ticker)

        if not shown_lots:
            return None
        return taxes_mod.reconcile(
            engine_option_pl, shown_lots, window=taxes_mod.disposition_window(shown_lots)
        )

    # ---- combined aggregation ----

    def _build_combined(self, filters: Filters | None) -> dict[str, Any]:
        if not self._accounts:
            raise ValueError("no accounts discovered under " + self.base_dir)

        payloads = {account_id: dashboard.build(filters) for account_id, dashboard in self._accounts.items()}
        labels = {row["id"]: row["label"] for row in self.list_accounts()}

        capital_series = _combine_capital_series(payloads)
        net_worth = _combine_net_worth(payloads)
        combined_portfolio = _combine_portfolio(payloads, capital_series)
        combined_trade_log = _combine_trade_log(payloads)
        combined_hedges = _combine_open_hedges(payloads)
        combined_csp_to_enter = _combine_csp_to_enter([p.get("csp_to_enter") for p in payloads.values()])
        combined_support_risk = _combine_support_risk([p.get("support_risk") for p in payloads.values()])
        combined_wheel_targets = _combine_wheel_targets(payloads, combined_csp_to_enter)
        combined_open_positions = _combine_open_positions(payloads)
        # Each Open positions row carries its wheel's banner Gap to Target
        # (None when the wheel has no banner row), same rule as one account's
        # own build -- re-read here so a CSP-phase gap uses the combined CSP
        # TO ENTER the row will display.
        _gap_by_cycle = {row["cycle_id"]: row["gap_pct"] for row in combined_wheel_targets}
        for _row in combined_open_positions:
            _row["gap_pct"] = _gap_by_cycle.get(_row["cycle_id"])
        combined_cc_candidates = _combine_cc_candidates(payloads)
        combined_csp_candidates = _combine_csp_candidates(
            payloads, sector_exposure(combined_trade_log.get("wheels", []))
        )
        combined_wheel_state = _combine_wheel_state(payloads)
        combined_benchmark = _combine_benchmark(payloads)
        combined_wheel_return = _combine_wheel_return(payloads)
        combined_earnings = _combine_earnings_in_view(payloads)
        _earn_rows = {r["ticker"]: r for r in combined_earnings["tickers"]}
        _earn_dates = {t: r["earnings_date"] for t, r in _earn_rows.items()}
        _earn_before_expiry = [r["ticker"] for r in combined_earnings["tickers"] if r["before_expiry"]]
        # Re-stamp the earnings columns on the combined Open positions rows;
        # days are counted from today (matching the candidate tables), so they
        # don't drift with each account's own transaction window.
        _today = date.today()
        for _row in combined_open_positions:
            _ed = (_earn_rows.get(_row["underlying"]) or {}).get("earnings_date")
            _row["earnings_date"] = _ed
            _row["days_to_earnings"] = (date.fromisoformat(_ed) - _today).days if _ed else None

        # Every account's assigned / called-away legs from the current month,
        # for the expiration calendar's faded "what just happened" bars.
        combined_recent_closes = [
            close
            for payload in payloads.values()
            for close in (payload.get("recent_closes") or [])
        ]
        combined_recent_closes.sort(key=lambda r: (r["close_date"], r["underlying"]))

        return {
            "meta": _combine_meta(payloads, labels, self._build_warnings),
            "portfolio": combined_portfolio,
            "insights": portfolio_insights(
                combined_portfolio,
                combined_trade_log.get("wheels", []),
                combined_hedges,
                wheel_return=combined_wheel_return,
                benchmark=combined_benchmark,
                wheel_state=combined_wheel_state,
            ),
            "cycles": _combine_cycles(payloads),
            "tickers": _combine_tickers(payloads),
            "capital_series": capital_series,
            "pnl_series": _combine_pnl_series(payloads),
            "pnl_history": pnlhistory.combine_pnl_history([p.get("pnl_history") for p in payloads.values()]),
            "ppd_series": _combine_ppd_series(payloads, combined_portfolio),
            "cash_flow": _combine_cash_flow(payloads, capital_series),
            "period_pl": {
                "weeks": _combine_period_pl(payloads, "weeks"),
                "months": _combine_period_pl(payloads, "months"),
            },
            "wheel_state": combined_wheel_state,
            "reconciliation": _combine_reconciliation(payloads),
            "net_worth": net_worth,
            "benchmark": combined_benchmark,
            "account_return": _combine_account_return(payloads),
            "wheel_return": combined_wheel_return,
            "trade_log": combined_trade_log,
            "open_hedges": combined_hedges,
            "wheel_targets": combined_wheel_targets,
            # Built from the combined Trade Log (already account-tagged), so a
            # ticker wheeled in two accounts is two bars, never one blended one.
            "open_wheel_pl": open_wheel_pl_rows(combined_trade_log.get("wheels", [])),
            "open_positions": combined_open_positions,
            "cc_candidates": combined_cc_candidates,
            "csp_candidates": combined_csp_candidates,
            "csp_to_enter": combined_csp_to_enter,
            "support_risk": combined_support_risk,
            "earnings_in_view": combined_earnings,
            "assignment_risk": assignment_mod.assignment_risk(combined_open_positions, net_worth),
            "expiration_calendar": expiration_mod.expiration_calendar(
                combined_open_positions, _earn_dates, recent_closes=combined_recent_closes
            ),
            "recent_closes": combined_recent_closes,
            "workflow": workflow_mod.classify_open_legs(combined_open_positions, _earn_before_expiry),
        }


# --------------------------------------------------------------------------
# Aggregation helpers (module-level, pure -- easy to unit test independent of
# discovery/I-O)
# --------------------------------------------------------------------------


def _combine_meta(
    payloads: dict[str, dict], labels: dict[str, str], registry_warnings: Sequence[str]
) -> dict[str, Any]:
    metas = [payload["meta"] for payload in payloads.values()]
    throughs = [meta["through"] for meta in metas if meta["through"]]
    first_dates = [meta["data_first_date"] for meta in metas if meta["data_first_date"]]
    last_dates = [meta["data_last_date"] for meta in metas if meta["data_last_date"]]
    return {
        "source": " + ".join(meta["source"] for meta in metas if meta["source"]),
        "sources": [source for meta in metas for source in meta["sources"]],
        "combined": True,
        "rows_parsed": sum(meta["rows_parsed"] for meta in metas),
        "rows_kept": sum(meta["rows_kept"] for meta in metas),
        "duplicates_removed": sum(meta["duplicates_removed"] for meta in metas),
        "generated_at": max((meta["generated_at"] for meta in metas), default=None),
        "through": max(throughs) if throughs else None,
        "data_first_date": min(first_dates) if first_dates else None,
        "data_last_date": max(last_dates) if last_dates else None,
        "available_tickers": sorted({ticker for meta in metas for ticker in meta["available_tickers"]}),
        "statuses": ["ACTIVE", "NO_ACTIVITY", "CLOSED"],
        "transactions_in_slice": sum(meta["transactions_in_slice"] for meta in metas),
        "transactions_total": sum(meta["transactions_total"] for meta in metas),
        "columns_swapped": any(meta["columns_swapped"] for meta in metas),
        "parse_warnings": [f"[{account_id}] {w}" for account_id, p in payloads.items() for w in p["meta"]["parse_warnings"]],
        "engine_warnings": [f"[{account_id}] {w}" for account_id, p in payloads.items() for w in p["meta"]["engine_warnings"]]
        + [f"[registry] {w}" for w in registry_warnings],
        "market_data_warnings": list(
            dict.fromkeys(w for meta in metas for w in meta.get("market_data_warnings") or [])
        ),
        "unmatched_closes": [
            {**item, "account_id": account_id} for account_id, p in payloads.items() for item in p["meta"]["unmatched_closes"]
        ],
        "filters": next(iter(metas))["filters"] if metas else {},
        "account_id": COMBINED_ACCOUNT_ID,
        "account_labels": labels,
        "accounts_included": list(payloads.keys()),
    }


def _combine_cycles(payloads: dict[str, dict]) -> list[dict]:
    """Concatenate every account's cycles, never re-merge them.

    ``cycle_id`` is generated independently per account (e.g. both accounts'
    first MU cycle would be "MU-1"), and the frontend uses it as a Set key for
    expand/collapse state -- so it must be made unique across accounts here, or
    expanding one account's row would spuriously expand the other's identically
    named cycle too.
    """
    combined = []
    for account_id, payload in payloads.items():
        for cycle in payload["cycles"]:
            tagged_id = f"{account_id}:{cycle['cycle_id']}"
            tagged = {**cycle, "account_id": account_id, "cycle_id": tagged_id}
            if tagged.get("legs"):
                tagged["legs"] = [{**leg, "cycle_id": tagged_id} for leg in tagged["legs"]]
            combined.append(tagged)
    combined.sort(key=lambda cycle: (cycle["start_date"] or "", cycle["underlying"]))
    return combined


def _combine_trade_log(payloads: dict[str, dict]) -> dict[str, Any]:
    """Concatenate every account's Trade Log wheels, tagging ``cycle_id`` the
    same way ``_combine_cycles`` does so click-through from the (already
    account-prefixed) timeline lines up.
    """
    wheels: list[dict] = []
    warnings: list[str] = []
    for account_id, payload in payloads.items():
        trade_log = payload.get("trade_log") or {}
        for wheel in trade_log.get("wheels", []):
            wheels.append(
                {**wheel, "account_id": account_id, "cycle_id": f"{account_id}:{wheel['cycle_id']}"}
            )
        warnings.extend(f"[{account_id}] {w}" for w in trade_log.get("warnings", []))
    wheels.sort(key=lambda wheel: (wheel["start_date"] or "", wheel["underlying"]))
    return {"wheels": wheels, "warnings": warnings}


def _combine_open_hedges(payloads: dict[str, dict]) -> list[dict]:
    """Every account's open hedges in one list, ``cycle_id`` account-prefixed to
    match the combined timeline / Trade Log; soonest-expiry first.
    """
    hedges: list[dict] = []
    for account_id, payload in payloads.items():
        for hedge in payload.get("open_hedges") or []:
            hedges.append(
                {**hedge, "account_id": account_id, "cycle_id": f"{account_id}:{hedge['cycle_id']}"}
            )
    hedges.sort(key=lambda hedge: hedge["days_to_expiry"])
    return hedges


def _combine_support_risk(maps: Sequence[dict[str, dict] | None]) -> dict[str, dict]:
    """One support warning per ticker across accounts. Every account reads the
    same daily price history for a ticker, so the entries agree; the first
    one wins, as a whole entry, so no ticker can show two values."""
    combined: dict[str, dict] = {}
    for entries in maps:
        for ticker, entry in (entries or {}).items():
            combined.setdefault(ticker, entry)
    return combined


def _combine_csp_to_enter(maps: Sequence[dict[str, dict] | None]) -> dict[str, dict]:
    """One CSP TO ENTER per ticker across accounts. Every account runs the
    same canonical calculation (``wheel/cspentry.py``) with no account-specific
    input -- the per-contract fee is the fixed $0.65 and the risk-free rate
    one constant -- on the same process-wide chain and price-history caches.
    Two entries can still differ when a price refresh lands between account
    builds, or when one account lacked an input the other had (e.g. a
    ticker live-priced in one account but only a candidate with no last
    price in another). So the pick is, in order: an entry whose market data
    was complete (``market_data_complete``) over one that was missing some,
    then the one calculated most recently (``calculated_at``); a full tie
    keeps the first. Whole entries are chosen, never mixed field by field,
    and none is invented: if every account's entry lacked data, the newest
    of those (NO QUALIFYING CSP with its reason) is what shows. Every
    combined surface reads that one entry, so the view never shows two
    values for a ticker."""

    def rank(entry: dict) -> tuple[bool, str]:
        # A payload without the flag predates it and is treated as complete.
        return (entry.get("market_data_complete", True), entry.get("calculated_at") or "")

    combined: dict[str, dict] = {}
    for entries in maps:
        for ticker, entry in (entries or {}).items():
            current = combined.get(ticker)
            if current is None or rank(entry) > rank(current):
                combined[ticker] = entry
    return combined


def _combine_wheel_targets(payloads: dict[str, dict], csp_to_enter: dict[str, dict] | None = None) -> list[dict]:
    """Every account's wheel price targets in one list, ``cycle_id``
    account-prefixed to match the combined timeline / Trade Log; the wheel
    closest to its target reads first, same ordering each account already uses.
    Gap to Target is recomputed against the combined ``csp_to_enter`` map (see
    ``_combine_csp_to_enter``), the CSP TO ENTER these rows display.
    """
    rows: list[dict] = []
    for account_id, payload in payloads.items():
        for row in payload.get("wheel_targets") or []:
            rows.append(
                {
                    **row,
                    "account_id": account_id,
                    "cycle_id": f"{account_id}:{row['cycle_id']}",
                    "gap_pct": wheel_target_gap_pct(
                        row, (csp_to_enter or {}).get(row["underlying"]), row.get("last_close")
                    ),
                }
            )
    rows.sort(key=lambda r: (abs(r["gap_pct"]) if r["gap_pct"] is not None else float("inf"), r["underlying"]))
    return rows


def _combine_open_positions(payloads: dict[str, dict]) -> list[dict]:
    """Every account's open covered calls / cash-secured puts in one list,
    ``cycle_id`` account-prefixed to match the combined timeline / Trade Log.
    Grouped by underlying then expiry, the same order each account already uses.
    """
    positions: list[dict] = []
    for account_id, payload in payloads.items():
        for position in payload.get("open_positions") or []:
            positions.append(
                {**position, "account_id": account_id, "cycle_id": f"{account_id}:{position['cycle_id']}"}
            )
    positions.sort(key=lambda p: (p["underlying"], p["expiration"] or "", p["strike"] or 0.0))
    return positions


def _combine_earnings_in_view(payloads: dict[str, dict]) -> dict[str, Any]:
    """One earnings-in-view block for the whole book. Earnings dates are a
    per-ticker fact, so accounts agree on them; ``before_expiry`` is OR-ed
    (a report that lands before *any* account's open leg on that ticker is a
    gap-risk for the book), and the shortest ``soonest_leg_expiry`` wins.
    """
    merged: dict[str, dict[str, Any]] = {}
    for payload in payloads.values():
        for row in ((payload.get("earnings_in_view") or {}).get("tickers")) or []:
            cur = merged.get(row["ticker"])
            if cur is None:
                merged[row["ticker"]] = dict(row)
                continue
            cur["before_expiry"] = cur["before_expiry"] or row["before_expiry"]
            a, b = cur.get("soonest_leg_expiry"), row.get("soonest_leg_expiry")
            cur["soonest_leg_expiry"] = min([x for x in (a, b) if x], default=None)
    rows = sorted(merged.values(), key=lambda r: r["days_to_earnings"])
    return {"tickers": rows, "within_7d": [r["ticker"] for r in rows if r["days_to_earnings"] <= 7]}


def _combine_cc_candidates(payloads: dict[str, dict]) -> list[dict]:
    """Every account's covered-call candidates in one list, ``cycle_id`` /
    ``wheel`` account-prefixed to match the combined Trade Log; sorted by
    underlying like each account's own table.
    """
    rows: list[dict] = []
    for account_id, payload in payloads.items():
        for row in payload.get("cc_candidates") or []:
            rows.append(
                {
                    **row,
                    "account_id": account_id,
                    "cycle_id": f"{account_id}:{row['cycle_id']}",
                    "wheel": f"{account_id}:{row['wheel']}" if row.get("wheel") else None,
                }
            )
    # Actionable (100+ share) rows first, then the sub-100 lots -- same order
    # each account's own table already uses.
    rows.sort(key=lambda r: (not r.get("meets_threshold", True), r["underlying"]))
    return rows


def _combine_csp_candidates(payloads: dict[str, dict], exposure: dict[str, float]) -> list[dict]:
    """One row per underlying across every account. Each account's raw
    past-wheel totals (``csp_candidate_history``, losing accounts included)
    are added per ticker (``merge_csp_history``), kept only if the merged
    history is still a winner, and the row rebuilt by the same
    ``csp_candidate_row`` a single account uses, so every rate is derived the
    same way and its stars are scored against ``exposure`` (this account's
    own sector exposure in a single-account view, the whole book's in the
    Combined view).

    Ticker facts (last price, sector, earnings, volatility, eligibility) come
    from any account that listed the ticker as a candidate: they are facts
    about the ticker, and that account already ran the eligibility filter.
    A ticker no account listed (ineligible everywhere, or a winner only once
    merged) has no facts on file and is left out rather than shown unchecked.
    """
    history = merge_csp_history([payload.get("csp_candidate_history") for payload in payloads.values()])
    facts_by_ticker: dict[str, dict] = {}
    for payload in payloads.values():
        for row in payload.get("csp_candidates") or []:
            facts_by_ticker.setdefault(row["underlying"], row)

    today = date.today()
    rows = []
    for ticker, agg in history.items():
        facts = facts_by_ticker.get(ticker)
        if facts is None or not is_csp_history_winner(agg):
            continue
        rows.append(csp_candidate_row(ticker, agg, facts, exposure.get(facts.get("sector") or "Unknown", 0.0), today))
    rows.sort(key=lambda r: (-r["star_breakdown"]["raw_stars"], -r["net_realized_pl"]))
    return rows


def _combine_tickers(payloads: dict[str, dict]) -> list[dict]:
    combined = [
        {**row, "account_id": account_id} for account_id, payload in payloads.items() for row in payload["tickers"]
    ]
    combined.sort(key=lambda row: (-row["net_realized_pl"], row["underlying"], row["account_id"]))
    return combined


def _carried_forward(points: list[dict], last_day: str) -> list[dict]:
    """``points`` plus one copy of the last one for each day to ``last_day``.

    Accounts are exported on different days. After its last record an account
    still holds what it held, so its capital carries on instead of dropping to
    $0 (an account that really closed out ends on a $0 point, carried as $0).
    """
    if not points:
        return points
    last = points[-1]
    first_missing = date.fromisoformat(last["date"]).toordinal() + 1
    end = date.fromisoformat(last_day).toordinal()
    return points + [{**last, "date": date.fromordinal(day).isoformat()} for day in range(first_missing, end + 1)]


def _combine_capital_series(payloads: dict[str, dict]) -> list[dict]:
    buckets: dict[str, dict[str, float]] = {}
    last_day = max((p["capital_series"][-1]["date"] for p in payloads.values() if p["capital_series"]), default="")
    for payload in payloads.values():
        for point in _carried_forward(payload["capital_series"], last_day):
            bucket = buckets.setdefault(
                point["date"],
                {"put": 0.0, "stock": 0.0, "call": 0.0, "long": 0.0, "spread": 0.0, "idle_stock": 0.0, "call_stock": 0.0},
            )
            for field_name in ("put", "stock", "call", "long", "spread", "idle_stock", "call_stock"):
                bucket[field_name] += point.get(field_name) or 0.0

    series: list[dict] = []
    for day in sorted(buckets):
        values = buckets[day]
        total = round(
            values["put"] + values["stock"] + values["call"] + values["long"] + values["spread"], 2
        )
        series.append(
            {
                "date": day,
                "put": round(values["put"], 2),
                "stock": round(values["stock"], 2),
                "call": round(values["call"], 2),
                "long": round(values["long"], 2),
                "spread": round(values["spread"], 2),
                "total": total,
                "idle_stock": round(values["idle_stock"], 2),
                "call_stock": round(values["call_stock"], 2),
            }
        )
    return series


def _combine_pnl_series(payloads: dict[str, dict]) -> list[dict]:
    """Sum each account's *daily* P/L by date, then recompute the running
    totals -- summing each account's own cumulative column by date would double
    count every day after the first account joins the series.
    """
    buckets: dict[str, dict[str, float]] = {}
    for payload in payloads.values():
        for point in payload["pnl_series"]:
            bucket = buckets.setdefault(point["date"], {"option_pl": 0.0, "stock_pl": 0.0})
            bucket["option_pl"] += point.get("option_pl") or 0.0
            bucket["stock_pl"] += point.get("stock_pl") or 0.0

    series: list[dict] = []
    cum_option = cum_stock = 0.0
    for day in sorted(buckets):
        option_pl = buckets[day]["option_pl"]
        stock_pl = buckets[day]["stock_pl"]
        cum_option += option_pl
        cum_stock += stock_pl
        series.append(
            {
                "date": day,
                "option_pl": round(option_pl, 2),
                "stock_pl": round(stock_pl, 2),
                "total_pl": round(option_pl + stock_pl, 2),
                "cum_option_pl": round(cum_option, 2),
                "cum_stock_pl": round(cum_stock, 2),
                "cum_total_pl": round(cum_option + cum_stock, 2),
            }
        )
    return series


def _combine_period_pl(payloads: dict[str, dict], key: str) -> list[dict]:
    """Sum every account's Periodic P/L rows (``key`` is ``"weeks"`` or
    ``"months"``) by their shared ``period`` key. Safe to merge by that key
    alone, unlike a date series: ``period`` is a deterministic function of the
    calendar (Monday-anchored ISO week, or ``YYYY-MM``), so two accounts'
    rows for the same period always describe the exact same span. Every field
    here is a plain per-period dollar figure, none of them running/cumulative,
    so summing across accounts needs no recomputation pass the way
    :func:`_combine_pnl_series` does.
    """
    buckets: dict[str, dict[str, Any]] = {}
    for payload in payloads.values():
        for row in (payload.get("period_pl") or {}).get(key, []):
            bucket = buckets.setdefault(
                row["period"],
                {
                    field_name: row[field_name]
                    for field_name in row
                    if field_name not in ("option_pl", "stock_pl", "total_realized_pl")
                },
            )
            for field_name in ("option_pl", "stock_pl", "total_realized_pl"):
                bucket[field_name] = bucket.get(field_name, 0.0) + (row.get(field_name) or 0.0)

    rows = []
    for period in sorted(buckets):
        row = dict(buckets[period])
        for field_name in ("option_pl", "stock_pl", "total_realized_pl"):
            row[field_name] = round(row.get(field_name, 0.0), 2)
        rows.append(row)
    return rows


def _combine_wheel_pnl_series(payloads: dict[str, dict]) -> list[dict]:
    """Sum each account's *wheel-only* daily P/L by date, running totals
    recomputed -- the same shape as :func:`_combine_pnl_series` but from
    ``pnl_series_wheel`` (non-wheel cycles excluded), used only to build the
    Combined PPD track.
    """
    buckets: dict[str, float] = {}
    for payload in payloads.values():
        for point in payload.get("pnl_series_wheel", []):
            buckets[point["date"]] = buckets.get(point["date"], 0.0) + (point.get("option_pl") or 0.0)
    series: list[dict] = []
    cum = 0.0
    for day in sorted(buckets):
        cum += buckets[day]
        series.append({"date": day, "option_pl": round(buckets[day], 2), "cum_option_pl": round(cum, 2)})
    return series


def _combine_ppd_series(payloads: dict[str, dict], combined_portfolio: dict[str, Any]) -> list[dict]:
    """Weekly Wheel PPD for the Combined view. Numerator is wheel-only option
    P/L summed across accounts; the running denominator uses the combined
    ``first_date`` so the last point matches the Combined Profit-Per-Day tile.
    """
    last = combined_portfolio.get("last_date")
    wheel_pnl = _combine_wheel_pnl_series(payloads)
    if not wheel_pnl or not last:
        return []
    return weekly_ppd_series(
        wheel_pnl,
        day_intervals_from_iso(combined_portfolio.get("wheel_open_intervals", [])),
        date.fromisoformat(last),
    )


# Additive cash columns of a cash-flow row (`wheel.cashflow._CashBucket`);
# `net_cash_flow` is re-derived from the first three, never summed.
_CASH_FLOW_SUM_FIELDS = ("gross_credits", "gross_debits", "fees", "option_cash_flow", "dividends", "account_charges")


def _combine_cash_flow(payloads: dict[str, dict], capital_series: list[dict]) -> dict[str, Any]:
    """Sum every account's monthly (and weekly) cash columns by period, then
    recompute average collateral and monthly yield from the already-combined
    ``capital_series`` -- never by averaging each account's own monthly yield
    %, which would weight a small account the same as a large one. Same
    principle ``_combine_portfolio`` applies to ROI/ROC, one level down.
    """

    def summed(rows_by_account, identity) -> dict[str, dict[str, Any]]:
        buckets: dict[str, dict[str, Any]] = {}
        for rows in rows_by_account:
            for row in rows:
                bucket = buckets.setdefault(
                    row["period"], {**{key: row[key] for key in identity}, **dict.fromkeys(_CASH_FLOW_SUM_FIELDS, 0.0)}
                )
                for key in _CASH_FLOW_SUM_FIELDS:
                    bucket[key] += row[key]
        return buckets

    def cash_fields(bucket: dict[str, Any]) -> dict[str, float]:
        cash = {key: round(bucket[key], 2) for key in _CASH_FLOW_SUM_FIELDS}
        cash["net_cash_flow"] = round(bucket["gross_credits"] - bucket["gross_debits"] - bucket["fees"], 2)
        return cash

    week_buckets = summed((p["cash_flow"].get("weeks", []) for p in payloads.values()), ("week_start", "week_end"))
    week_rows = [
        {"period": period, "week_start": b["week_start"], "week_end": b["week_end"], **cash_fields(b)}
        for period, b in sorted(week_buckets.items())
    ]

    month_buckets = summed((p["cash_flow"]["months"] for p in payloads.values()), ("year", "month"))
    capital_points = [(date.fromisoformat(point["date"]), point["total"]) for point in capital_series]

    rows: list[dict] = []
    for period, bucket in sorted(month_buckets.items()):
        avg_collateral = cf.month_average_collateral(capital_points, bucket["year"], bucket["month"])
        net = bucket["gross_credits"] - bucket["gross_debits"] - bucket["fees"]
        rows.append(
            {
                "year": bucket["year"],
                "month": bucket["month"],
                "period": period,
                **cash_fields(bucket),
                "avg_collateral": round(avg_collateral, 2),
                "monthly_yield_pct": round(100.0 * net / avg_collateral, 4) if avg_collateral > 1e-9 else None,
            }
        )

    throughs = [
        date.fromisoformat(payload["meta"]["through"]) for payload in payloads.values() if payload["meta"]["through"]
    ]
    through = max(throughs) if throughs else date.today()
    return {"months": rows, "weeks": week_rows, "trailing": cf.range_summary(rows, capital_points, through)}


def _combine_wheel_state(payloads: dict[str, dict]) -> dict[str, Any]:
    """Sum every account's own wheel-state buckets -- amounts and cycle
    counts add, ticker sets union, since each account's cycles are distinct
    positions (no cross-account collision to dedupe, unlike combined cycle
    ids elsewhere in this module). ``active_cycles`` sums the same way: each
    account already reports its own unique count, and accounts don't share
    cycles.
    """
    keys = ("puts", "calls", "holding", "other")
    part_keys = (
        "put_collateral",
        "calls_cost_basis",
        "calls_strike_estimate",
        "holding_cost_basis",
        "long_option_debit",
        "spread_collateral",
    )
    buckets: dict[str, dict[str, Any]] = {
        key: {"amount": 0.0, "cycles": 0, "tickers": set()} for key in keys
    }
    parts: dict[str, float] = {key: 0.0 for key in part_keys}
    active_cycles = 0
    for payload in payloads.values():
        state = payload.get("wheel_state") or {}
        for key in keys:
            bucket = (state.get("buckets") or {}).get(key) or {}
            buckets[key]["amount"] += bucket.get("amount", 0.0)
            buckets[key]["cycles"] += bucket.get("cycles", 0)
            buckets[key]["tickers"].update(bucket.get("tickers", []))
        for key in part_keys:
            parts[key] += (state.get("parts") or {}).get(key, 0.0)
        active_cycles += state.get("active_cycles", 0)

    return {
        "buckets": {
            key: {
                "amount": round(bucket["amount"], 2),
                "cycles": bucket["cycles"],
                "tickers": sorted(bucket["tickers"]),
            }
            for key, bucket in buckets.items()
        },
        "parts": {key: round(amount, 2) for key, amount in parts.items()},
        "active_cycles": active_cycles,
    }


def _combine_option_books(books: list[dict[str, dict[str, float]]]) -> dict[str, dict[str, float]]:
    """Field-by-field sum of each account's (cent-rounded) option books."""
    names = {name for book in books for name in book}
    return {
        name: {
            key: round(sum((book.get(name) or {}).get(key) or 0.0 for book in books), 2)
            for key in {k for book in books for k in (book.get(name) or {})}
        }
        for name in sorted(names)
    }


def _combine_portfolio(payloads: dict[str, dict], capital_series: list[dict]) -> dict[str, Any]:
    portfolios = [payload["portfolio"] for payload in payloads.values()]
    first_dates = [p["first_date"] for p in portfolios if p["first_date"]]
    last_dates = [p["last_date"] for p in portfolios if p["last_date"]]

    combined: dict[str, Any] = {
        "cycles": sum(p["cycles"] for p in portfolios),
        "active_cycles": sum(p["active_cycles"] for p in portfolios),
        "tickers": len({row["underlying"] for payload in payloads.values() for row in payload["tickers"]}),
        "first_date": min(first_dates) if first_dates else None,
        "last_date": max(last_dates) if last_dates else None,
        "premium_received": sum(p["premium_received"] for p in portfolios),
        "premium_paid": sum(p["premium_paid"] for p in portfolios),
        "option_realized_pl": sum(p["option_realized_pl"] for p in portfolios),
        "wheel_option_realized_pl": sum(p.get("wheel_option_realized_pl", p["option_realized_pl"]) for p in portfolios),
        "wheel_core_realized_pl": sum(p["wheel_core_realized_pl"] for p in portfolios),
        "hedge_realized_pl": sum(p["hedge_realized_pl"] for p in portfolios),
        "spread_realized_pl": sum(p.get("spread_realized_pl", 0.0) for p in portfolios),
        "spread_assigned_stock_realized_pl": sum(
            p.get("spread_assigned_stock_realized_pl", 0.0) for p in portfolios
        ),
        "spread_with_shares_realized_pl": sum(p.get("spread_with_shares_realized_pl", 0.0) for p in portfolios),
        "option_realized_with_spread_shares_pl": sum(
            p.get("option_realized_with_spread_shares_pl", p["option_realized_pl"]) for p in portfolios
        ),
        "option_books": _combine_option_books([p.get("option_books") or {} for p in portfolios]),
        "stock_realized_pl": sum(p["stock_realized_pl"] for p in portfolios),
        "net_realized_pl": sum(p["net_realized_pl"] for p in portfolios),
        "open_premium": sum(p["open_premium"] for p in portfolios),
        "open_short_premium": sum(p["open_short_premium"] for p in portfolios),
        "fees": sum(p["fees"] for p in portfolios),
        "total_legs": sum(p["total_legs"] for p in portfolios),
        "open_legs": sum(p["open_legs"] for p in portfolios),
        "rolls": sum(p["rolls"] for p in portfolios),
        "assignments": sum(p["assignments"] for p in portfolios),
        "wins": sum(p["wins"] for p in portfolios),
        "losses": sum(p["losses"] for p in portfolios),
        "total_initial_collateral": sum(p["total_initial_collateral"] for p in portfolios),
        "dividends_received": sum(p["dividends_received"] for p in portfolios),
        "stock_unrealized_pl": sum(p["stock_unrealized_pl"] for p in portfolios),
        "option_open_pl": sum(p.get("option_open_pl", 0.0) for p in portfolios),
    }
    # Same "any gap taints the whole" rule portfolio_metrics() applies one
    # level down: True only when every account that has an open leg marked
    # all of them to a real quote.
    combined["option_open_pl_marked"] = bool(combined["open_legs"]) and all(
        p.get("option_open_pl_marked", False) for p in portfolios if p.get("open_legs", 0) > 0
    )

    # A day counts once however many accounts had a wheel open that day, so the
    # Combined open days are the union of every account's intervals, not a sum.
    combined_intervals = merge_day_intervals(
        (date.fromisoformat(first), date.fromisoformat(last))
        for p in portfolios
        for first, last in p.get("wheel_open_intervals", [])
    )
    combined["wheel_open_intervals"] = [(first.isoformat(), last.isoformat()) for first, last in combined_intervals]
    combined["open_days"] = open_day_count(combined_intervals)
    # Wheel-only numerator, matching portfolio_metrics after the is_wheel split.
    combined["profit_per_day"] = (
        combined["wheel_option_realized_pl"] / combined["open_days"] if combined["open_days"] else None
    )
    decided = combined["wins"] + combined["losses"]
    combined["win_rate_pct"] = round(100.0 * combined["wins"] / decided, 2) if decided else None

    # Weighted by each account's own decided-leg count, the same principle
    # portfolio_metrics() applies one level down (weighting per-cycle averages
    # by trade count rather than treating every cycle/account as equally sized).
    weighted = [
        (p["avg_days_in_trade"], p["wins"] + p["losses"]) for p in portfolios if p["avg_days_in_trade"] is not None
    ]
    total_weight = sum(weight for _, weight in weighted)
    combined["avg_days_in_trade"] = (
        round(sum(days * weight for days, weight in weighted) / total_weight, 2) if total_weight else None
    )

    # ROI/ROC are recomputed from the combined capital series' own time-weighted
    # average -- never averaged from each account's own percentage. See module
    # docstring: averaging would weight a small account the same as a large one.
    avg_capital = time_weighted_average(capital_series, value=lambda point: point["total"])
    combined["capital_deployed_now"] = round(capital_series[-1]["total"], 2) if capital_series else 0.0
    combined["peak_capital"] = round(max((point["total"] for point in capital_series), default=0.0), 2)
    combined["avg_capital"] = round(avg_capital, 2)

    # The denominator these ratios actually divide by, published under the same
    # key the single-account payload uses, so one UI tooltip can quote the real
    # figure in either view. Here it is the whole combined series: the combined
    # series carries no per-cycle is_wheel split to narrow it by, so a
    # directional long in any sub-account is inside this average (the
    # single-account path excludes one).
    combined["wheel_avg_capital"] = round(avg_capital, 2)

    combined["roi_on_avg_wheel_pct"], combined["annualized_wheel_roc_pct"] = roi_and_annualized(
        combined["wheel_option_realized_pl"], avg_capital, combined["open_days"]
    )

    # Same figures again, narrowed to capital actually backing an open put or
    # covered call (see wheel/metrics.py's CapitalPoint.working_capital and
    # PortfolioMetrics.avg_active_capital) -- recomputed from the combined
    # series' own `total - idle_stock` per day, for the same averaging-bias
    # reason as avg_capital above.
    def active_capital(point: dict) -> float:
        return point["total"] - (point.get("idle_stock") or 0.0)

    avg_active_capital = time_weighted_average(capital_series, value=active_capital)
    combined["active_capital_deployed_now"] = round(active_capital(capital_series[-1]), 2) if capital_series else 0.0
    combined["peak_active_capital"] = round(
        max((active_capital(point) for point in capital_series), default=0.0), 2
    )
    combined["avg_active_capital"] = round(avg_active_capital, 2)

    combined["wheel_avg_active_capital"] = round(avg_active_capital, 2)

    combined["roi_on_avg_active_capital_pct"], combined["annualized_active_wheel_roc_pct"] = roi_and_annualized(
        combined["wheel_option_realized_pl"], avg_active_capital, combined["open_days"]
    )

    # Dual-track pair, quoted against total_initial_collateral -- the sum of
    # every account's own summed-per-cycle initial collateral, a different
    # denominator from avg_capital above -- and, like every other combined
    # figure here, recomputed from the combined absolutes rather than
    # averaging each account's own percentage.
    combined["wheel_initial_collateral"] = combined["total_initial_collateral"]

    combined["net_option_yield_pct"], combined["annualized_net_option_yield_pct"] = roi_and_annualized(
        combined["wheel_option_realized_pl"], combined["total_initial_collateral"], combined["open_days"]
    )
    position_pl = total_position_pl(
        option_realized_pl=combined["option_realized_pl"],
        option_open_pl=combined["option_open_pl"],
        stock_realized_pl=combined["stock_realized_pl"],
        stock_unrealized_pl=combined["stock_unrealized_pl"],
        dividends_received=combined["dividends_received"],
    )
    combined["total_position_roi_pct"], combined["annualized_total_position_roi_pct"] = roi_and_annualized(
        position_pl, combined["total_initial_collateral"], combined["open_days"]
    )
    # Same five-term sum as PortfolioMetrics.mark_to_market_pl / the per-wheel
    # Trade Log tile, just over the already-combined totals above -- where the
    # whole account (every sub-account) really stands right now, not just
    # what every sub-account has already banked.
    # Each account's figure is already the sum of its wheels' cent-rounded
    # parts (PortfolioMetrics.mark_to_market_pl), so adding the accounts keeps
    # Combined equal to the sum of every wheel to the cent.
    combined["mark_to_market_pl"] = sum(p["mark_to_market_pl"] for p in portfolios)

    for money_key in (
        "premium_received",
        "premium_paid",
        "option_realized_pl",
        "wheel_option_realized_pl",
        "wheel_core_realized_pl",
        "hedge_realized_pl",
        "spread_realized_pl",
        "spread_assigned_stock_realized_pl",
        "spread_with_shares_realized_pl",
        "option_realized_with_spread_shares_pl",
        "stock_realized_pl",
        "net_realized_pl",
        "open_premium",
        "open_short_premium",
        "fees",
        "total_initial_collateral",
        "dividends_received",
        "stock_unrealized_pl",
        "option_open_pl",
        "mark_to_market_pl",
        "profit_per_day",
    ):
        if combined[money_key] is not None:  # profit_per_day is None with no open wheel day
            combined[money_key] = round(combined[money_key], 2)

    return combined


def _combine_reconciliation(payloads: dict[str, dict]) -> dict[str, Any]:
    records = [payload["reconciliation"] for payload in payloads.values()]
    rows_checked_total = sum(r["rows_checked"] for r in records)
    checkable_total = sum(r["rows_checked"] + len(r["row_failures"]) for r in records)
    return {
        "file_cash_total": round(sum(r["file_cash_total"] or 0.0 for r in records), 2),
        "model_cash_total": round(sum(r["model_cash_total"] or 0.0 for r in records), 2),
        "unmatched_cash": round(sum(r["unmatched_cash"] or 0.0 for r in records), 2),
        "equity_cash_total": round(sum(r["equity_cash_total"] or 0.0 for r in records), 2),
        "equity_rows": sum(r["equity_rows"] for r in records),
        "non_trade_rows": sum(r["non_trade_rows"] for r in records),
        "delta": round(sum(r["delta"] for r in records), 6),
        "balanced": all(r["balanced"] for r in records),
        "rows_checked": rows_checked_total,
        "row_failures": [
            {**failure, "account_id": account_id}
            for account_id, payload in payloads.items()
            for failure in payload["reconciliation"]["row_failures"]
        ],
        "reconcile_rate_pct": round(100.0 * rows_checked_total / max(1, checkable_total), 4),
        "synthetic_assignment_cash": round(sum(r["synthetic_assignment_cash"] or 0.0 for r in records), 2),
        "note": "These figures add up every account. Switch to a single account to see its own detail.",
    }


def _combine_net_worth(payloads: dict[str, dict]) -> dict[str, Any]:
    entries = [(account_id, payload["net_worth"]) for account_id, payload in payloads.items()]
    warnings = [f"[{account_id}] {w}" for account_id, net_worth in entries for w in net_worth["warnings"]]
    available = [(account_id, net_worth) for account_id, net_worth in entries if net_worth["available"]]

    if not available:
        return {
            "available": False,
            "warnings": warnings or ["no account has a Portfolio Positions snapshot yet"],
            "accounts": [],
        }

    totals = {
        "total_value": 0.0,
        "cash_total": 0.0,
        "equity_value": 0.0,
        "option_value": 0.0,
        "wheel_capital_deployed": 0.0,
        "untracked_equity_value": 0.0,
        "cash_pending_since_snapshot": 0.0,
    }
    accounts_out = []
    for account_id, net_worth in available:
        accounts_out.append({**net_worth, "account_id": account_id})
        for key in totals:
            totals[key] += net_worth[key] or 0.0

    return {
        "available": True,
        "warnings": warnings,
        "accounts": accounts_out,
        "combined": {key: round(value, 2) for key, value in totals.items()},
    }


def _sparse_series_by_date(series: Sequence[dict], key: str) -> list[tuple[date, float]]:
    """``(date, value)`` pairs from a per-account benchmark/net-worth series,
    sorted and with unknown (``None``) values dropped -- the raw material for
    :func:`_forward_fill_at`.
    """
    points = [(date.fromisoformat(row["as_of"]), row[key]) for row in series if row.get(key) is not None]
    points.sort(key=lambda item: item[0])
    return points


def _forward_fill_at(points: list[tuple[date, float]], as_of: date) -> float | None:
    """The last known value at or before ``as_of``, or ``None`` if ``points``
    has nothing that early yet.

    Used to combine two accounts' independently-sampled Positions-snapshot
    series: account A's own value on a date only account B happened to
    snapshot is not "unknown" (which would understate the combined total on
    every date the accounts' snapshots don't land on exactly the same day)
    -- it is A's own last real reading, carried forward, same as any other
    infrequently-sampled time series.
    """
    value = None
    for point_date, point_value in points:
        if point_date > as_of:
            break
        value = point_value
    return value


def _round_or_none(figure: float | None) -> float | None:
    return round(figure, 2) if figure is not None else None


def _pool_account_events(
    payloads: dict[str, dict], results: Sequence[tuple[str, dict]]
) -> list[bm.CashFlowEvent]:
    """Every account's opening value and later money moves in one list.
    ``results``: ``(account_id, payload with cash_flow_events)`` for the
    accounts in the total."""
    # Money moved between two accounts that are both already in the total never
    # entered or left it. Dropped by the account the row names, not by pairing
    # the two sides: the other account's export may end before the transfer.
    # Before the other account's opening balance the row does count, since that
    # balance is where the money comes back in.
    joined_on = {
        (payloads[account_id].get("net_worth") or {}).get("account_number"): min(
            event["date"] for event in account_payload["cash_flow_events"]
        )
        for account_id, account_payload in results
    }

    def _between_own_accounts(event: dict) -> bool:
        joined = joined_on.get(bm.counterparty_account(event["label"]) or "")
        return event["kind"] != "OPENING_BALANCE" and joined is not None and joined < event["date"]

    pooled_events: list[bm.CashFlowEvent] = []
    for account_id, account_payload in results:
        for event in account_payload["cash_flow_events"]:
            if _between_own_accounts(event):
                continue
            pooled_events.append(
                bm.CashFlowEvent(
                    date=date.fromisoformat(event["date"]),
                    amount=event["amount"],
                    label=f"[{account_id}] {event['label']}",
                    source=account_id,
                    kind=event["kind"],
                )
            )
    return pooled_events


def _combine_account_return(payloads: dict[str, dict]) -> dict[str, Any]:
    """The whole-account return for all accounts together over the selected
    range (``Dashboard._build_account_return``). One account with no value on
    file at the range's edge makes the range unavailable: a total that quietly
    left that account out would be some other set of accounts' return."""
    entries = {
        account_id: payload["account_return"]
        for account_id, payload in payloads.items()
        if payload.get("account_return")
    }

    def pooled(results: list[tuple[str, dict]], range_selected: bool) -> dict[str, Any]:
        combined = bm.account_return(
            _pool_account_events(payloads, results),
            sum(entry["end_value"] for _, entry in results),
            max(date.fromisoformat(entry["as_of"]) for _, entry in results),
            range_selected=range_selected,
        )
        combined["accounts_counted"] = len(results)
        combined["start_sources"] = sorted({source for _, entry in results for source in entry["start_sources"]})
        return combined

    missing = {a: e["missing_value_on"] for a, e in entries.items() if e.get("missing_value_on")}
    measured = [(a, e) for a, e in entries.items() if e["available"]]
    whole = [(a, e["since_first_value"]) for a, e in entries.items() if (e.get("since_first_value") or {}).get("available")]
    since_first_value = pooled(whole, False) if whole else None
    if measured and not missing:
        return {**pooled(measured, measured[0][1]["range_selected"]), "since_first_value": since_first_value}
    return {
        "available": False,
        "range_selected": bool(missing),
        "missing_value_on": min(missing.values()) if missing else None,
        "missing_accounts": sorted(missing),
        "since_first_value": since_first_value,
    }


def _combine_benchmark(payloads: dict[str, dict]) -> dict[str, Any]:
    entries = [(account_id, payload["benchmark"]) for account_id, payload in payloads.items()]
    warnings = [f"[{account_id}] {w}" for account_id, benchmark_payload in entries for w in benchmark_payload["warnings"]]
    available = [(account_id, benchmark_payload) for account_id, benchmark_payload in entries if benchmark_payload["available"]]

    if not available:
        return {
            "available": False,
            "warnings": warnings or ["no account has enough snapshots yet for a benchmark comparison"],
        }

    as_of = max(date.fromisoformat(benchmark_payload["as_of"]) for _, benchmark_payload in available)
    pooled_events = _pool_account_events(payloads, available)
    start = min(event.date for event in pooled_events)
    actual_terminal_value = sum(benchmark_payload["actual"]["terminal_value"] for _, benchmark_payload in available)

    # Every index each account replayed (SPY first). Each account's `benchmarks`
    # list is authoritative for the names; fall back to the legacy single entry.
    index_names: list[str] = []
    for _, bp in available:
        for entry in bp.get("benchmarks") or [bp["benchmark"]]:
            if entry["name"] not in index_names:
                index_names.append(entry["name"])

    def _index_terminal(name: str) -> float | None:
        totals = []
        for _, bp in available:
            entry = next(
                (e for e in (bp.get("benchmarks") or [bp["benchmark"]]) if e["name"] == name), None
            )
            totals.append(entry["terminal_value"] if entry else None)
        return sum(totals) if all(v is not None for v in totals) else None

    benchmark_entries = []
    for name in index_names:
        terminal = _index_terminal(name)
        index_result = bm.compare_to_benchmark(pooled_events, actual_terminal_value, terminal, as_of)
        benchmark_entries.append(
            {
                "name": name,
                "terminal_value": round(terminal, 2) if terminal is not None else None,
                "xirr_pct": round(index_result.benchmark_xirr_pct, 2)
                if index_result.benchmark_xirr_pct is not None
                else None,
                "return_pct": _round_or_none(bm.headline_return(index_result.benchmark_xirr_pct, start, as_of)[0]),
                "value_added": round(index_result.value_added, 2)
                if index_result.value_added is not None
                else None,
            }
        )

    benchmark_terminal_value = _index_terminal(index_names[0]) if index_names else None
    result = bm.compare_to_benchmark(pooled_events, actual_terminal_value, benchmark_terminal_value, as_of)

    return_pct, annualized = bm.headline_return(result.actual_xirr_pct, start, as_of)

    # Each account's own series only has a point on the dates *it* happened to
    # snapshot -- summing by exact date match would silently drop (or
    # understate) every day the accounts' Positions exports weren't taken on
    # the same day, which is the common case, not the exception. Forward-fill
    # each account's own last-known value across the *union* of every
    # account's snapshot dates instead, so the combined total on any given
    # day reflects every account's most recent real reading, not just
    # whichever accounts happened to snapshot that exact day.
    actual_by_account = {account_id: _sparse_series_by_date(bp["series"], "actual_value") for account_id, bp in available}
    # For each index: the legacy "benchmark_value" key holds the primary index;
    # each additional index has its own "benchmark_value_<name>" key.
    series_key = {name: ("benchmark_value" if i == 0 else f"benchmark_value_{name.lower()}")
                  for i, name in enumerate(index_names)}
    by_account_by_index = {
        name: {aid: _sparse_series_by_date(bp["series"], series_key[name]) for aid, bp in available}
        for name in index_names
    }
    all_dates = sorted({date.fromisoformat(point["as_of"]) for _, bp in available for point in bp["series"]})

    series = []
    for day in all_dates:
        actual_total = 0.0
        accounts_counted = 0
        for account_id, _ in available:
            actual_value = _forward_fill_at(actual_by_account[account_id], day)
            if actual_value is not None:
                actual_total += actual_value
                accounts_counted += 1
        if not accounts_counted:
            continue
        point = {"as_of": day.isoformat(), "actual_value": round(actual_total, 2)}
        # The line jumps when an account's first record joins; say how many are in.
        point["accounts_counted"], point["accounts_total"] = accounts_counted, len(available)
        for name in index_names:
            total = 0.0
            known = True
            for account_id, _ in available:
                value = _forward_fill_at(by_account_by_index[name][account_id], day)
                if value is None:
                    known = False
                else:
                    total += value
            point[series_key[name]] = round(total, 2) if known else None
        series.append(point)

    return {
        "available": True,
        "warnings": warnings,
        "as_of": as_of.isoformat(),
        "cash_flow_events": [
            {"date": event.date.isoformat(), "amount": round(event.amount, 2), "label": event.label, "kind": event.kind}
            for event in sorted(pooled_events, key=lambda event: event.date)
        ],
        "period_start": start.isoformat(),
        "actual": {
            "terminal_value": round(actual_terminal_value, 2),
            "xirr_pct": round(result.actual_xirr_pct, 2) if result.actual_xirr_pct is not None else None,
            "return_pct": _round_or_none(return_pct),
            "return_annualized": annualized,
        },
        "benchmark": benchmark_entries[0] if benchmark_entries else {"name": "SPY", "terminal_value": None, "xirr_pct": None},
        "benchmarks": benchmark_entries,
        "value_added": round(result.value_added, 2) if result.value_added is not None else None,
        "series": series,
    }


def _combine_wheel_return(payloads: dict[str, dict]) -> dict[str, Any]:
    """Same pooling pattern as ``_combine_benchmark`` above, minus the SPY
    replay: every account's own wheel-only cash-flow events are pooled and
    the XIRR resolved once, over the combined timeline -- never averaged
    from each account's own percentage, which would weight a small account
    the same as a large one (see this module's own docstring).
    """
    entries = [(account_id, payload["wheel_return"]) for account_id, payload in payloads.items()]
    warnings = [f"[{account_id}] {w}" for account_id, wr in entries for w in wr["warnings"]]
    available = [(account_id, wr) for account_id, wr in entries if wr["available"]]

    if not available:
        return {
            "available": False,
            "warnings": warnings or ["no account has enough wheel activity yet to compute a return"],
        }

    pooled_events: list[bm.CashFlowEvent] = []
    for account_id, wr in available:
        for event in wr["cash_flow_events"]:
            pooled_events.append(
                bm.CashFlowEvent(
                    date=date.fromisoformat(event["date"]),
                    amount=event["amount"],
                    label=f"[{account_id}] {event['label']}",
                    source=account_id,
                    kind="WHEEL",
                )
            )

    as_of = max(date.fromisoformat(wr["as_of"]) for _, wr in available)
    terminal_value = sum(wr["terminal_value"] for _, wr in available)
    result = bm.compare_to_benchmark(pooled_events, terminal_value, None, as_of)

    if result.actual_xirr_pct is None:
        return {
            "available": False,
            "warnings": warnings
            + ["combined wheel cash flows don't yet have enough sign variation (money in AND money out) to solve for a rate"],
        }

    start = min(event.date for event in pooled_events)
    return_pct, annualized = bm.headline_return(result.actual_xirr_pct, start, as_of)
    return {
        "available": True,
        "warnings": warnings,
        "as_of": as_of.isoformat(),
        "period_start": start.isoformat(),
        "terminal_value": round(terminal_value, 2),
        "xirr_pct": round(result.actual_xirr_pct, 2),
        "return_pct": _round_or_none(return_pct),
        "return_annualized": annualized,
        "cash_flow_events": [
            {"date": event.date.isoformat(), "amount": round(event.amount, 2), "label": event.label}
            for event in sorted(pooled_events, key=lambda event: event.date)
        ],
    }
