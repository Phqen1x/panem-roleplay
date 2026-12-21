"""Default tunables (Spec §10). Overridable at runtime by `data/tuning.yaml`
via `panem_shared.content.loader.load_tuning`, which is why every name here
is also a plain module-level constant: callers needing a live-tunable value
should go through the loaded tuning dict, and these remain the shipped
defaults and the fallback when a key is absent from `tuning.yaml`.
"""

from __future__ import annotations

TICKS_PER_DAY = 24
DAYS_PER_MONTH = 30

STARTING_MONEY = 40

SHIFT_DURATION_TICKS = 6
MISSES_TO_MASTERY_PENALTY = 3
"""Missing this many shifts in a row (or more) costs the character mastery
progress -- see `SHIFT_MASTERY_MISS_PENALTY` -- rather than the job itself;
jobs are no longer taken away for missed work (`panem_sim.systems.jobs` used
to fire a character at `MISSES_TO_FIRE`, a constant retired along with that
behavior)."""
SHIFT_MASTERY_MISS_PENALTY = 1
"""`Character.shifts_completed` lost (floored at 0) for every missed shift
once a character's `consecutive_missed` streak reaches
`MISSES_TO_MASTERY_PENALTY` -- so a habitual no-show's job-level progress
erodes for as long as the streak continues, the same way working a shift
builds it up one at a time."""
NEW_HIRE_GRACE_DAYS = 10
PLAYER_OUTPUT_WEIGHT = 0.35

WORK_GAME_WIN_WAGE_MULT = 1.5
WORK_GAME_LOSE_WAGE_MULT = 0.4
"""`/work`'s minigame (Minesweeper, `panem_api`'s Activity frontend):
winning pays `job.wage * WIN`, losing pays `job.wage * LOSE` -- replacing
the option-multiplier axis a player's free choice used to control (see
`panem_shared.shifts.resolve_shift_game`)."""
WORK_GAME_GRACE_TICKS = 1
"""How long past a shift's `tick_due` a *started* (`Shift.started_at_tick`
set) minigame stays open rather than being marked missed -- long enough
to actually go finish a Minesweeper board without racing the clock, short
enough that an abandoned game doesn't block a new shift from ever opening
or let `/work` be called well outside the character's own shift period.
This used to be a full `TICKS_PER_DAY` (24 ticks -- a whole extra day),
which let a player who'd merely launched the Activity once keep working
that same shift on later ticks long after it was due, drifting through
phases that had nothing to do with their assigned `shift_phase` and
blocking the next day's shift from ever opening (it stayed "still open"
right through the next occurrence of that phase). A short grace still
covers finishing the board in progress; it no longer doubles as an
open-ended extra work window."""

NO_ACTIVITY_WORK_WIN_PROBABILITY = 0.6
"""`/work` without `ACTIVITY_PUBLIC_URL` configured (no Minesweeper board to
actually win or lose) resolves immediately with a coin-flip at this
probability instead -- the classic 3-option choose-your-risk menu was
retired along with the `jobs.yaml` catalog it was authored against, so
win/lose is now the only outcome axis `/work` has, configured or not."""

DISTRICT_WEALTH_WAGE_MULT_MAX = 1.5
DISTRICT_WEALTH_WAGE_MULT_MIN = 0.5
"""The two ends of the per-district wage scale `panem_shared.shifts.
district_wealth_multiplier` interpolates between, keyed purely on
`District.id` (0..12, canon's own wealth ordering -- the Capitol is
richest, District Twelve poorest, with the career/luxury districts ahead
of the outlying ones in between). No content authoring needed: this is a
straight line from `MAX` at id 0 to `MIN` at id 12, not a per-district
value someone has to hand-tune and keep in sync as new districts change."""

PLAYER_JOB_BASE_WAGE = 20.0
"""Every player job pays from this same flat base now that a job is a
free-typed title (`Character.job_title`) rather than a catalog entry with
its own authored wage -- `panem_shared.job_levels`' level multiplier,
`district_wealth_multiplier`'s per-district scale, and
`WORK_GAME_WIN_WAGE_MULT`/`LOSE` stack on top of it, and
`panem_sim.systems.economy`'s market price on top of that again.
`panem_shared.shifts.resolve_shift_game` divides the final result by
`SHIFT_DURATION_TICKS`: this is meant as one shift's total pay, but a
shift can now be worked once per tick across its whole `SHIFT_DURATION_
TICKS`-tick window (see "Notes on working a shift multiple times per
tick" in the README) rather than once total, so paying the full base
wage on every one of those works would pay up to `SHIFT_DURATION_TICKS`x
too much for the same shift."""

PLAYER_SHIFT_OUTPUT_QTY = 1.0
"""FR-ECO rework: every completed player shift (win or lose -- they still
did the work) produces exactly one unit of their home district's quota
good (`District.quota.good`, e.g. District 12's coal), feeding
`panem_sim.systems.economy`'s supply the same way `Job.produces` used to."""

JOB_LEVEL_SHIFT_THRESHOLDS: dict[str, int] = {
    "apprentice": 0,
    "novice": 28,
    "journeyman": 84,  # 28 + 56
    "master": 168,  # 84 + 84
    "expert": 280,  # 168 + 112
}
"""Cumulative `Character.shifts_completed` needed to reach each `JobLevel`
(`panem_shared.job_levels.job_level_for_shifts`)."""

JOB_LEVEL_WAGE_MULTIPLIERS: dict[str, float] = {
    "apprentice": 1.0,
    "novice": 1.5,
    "journeyman": 2.0,
    "master": 2.5,
    "expert": 3.0,
}
"""Wage multiplier for each `JobLevel`, +0.5x per level -- stacks with
(multiplies on top of) the win/lose outcome multiplier, per
`panem_shared.shifts.resolve_shift_game`."""

JOB_LEVEL_BONUS_GOOD_CHANCE: dict[str, float] = {
    "apprentice": 0.05,
    "novice": 0.15,
    "journeyman": 0.30,
    "master": 0.45,
    "expert": 0.60,
}
"""Chance of producing a *second* unit of the district's quota good on a
won shift, scaled by `JobLevel` the same way `JOB_LEVEL_WAGE_MULTIPLIERS`
is -- a Master at their trade is more likely to turn a good shift into
extra output than an Apprentice is, on top of already earning a bigger
wage for it. Only ever rolled on a win (`panem_shared.shifts.
resolve_shift_game`): a skipped/neutral shift always produces exactly one
unit regardless of level, and a real loss produces none."""

PRICE_EXPONENT = 0.5
PRICE_CLAMP_MIN = 0.4
PRICE_CLAMP_MAX = 4.0
PRICE_EMA_ALPHA = 0.2
SELL_DISCOUNT = 0.85
ILLICIT_PRICE_MULT = 0.6

CAPITOL_CUT_FRACTION = 0.10
"""The Capitol's off-the-top skim of every good's *national* daily
production (`panem_sim.systems.economy`'s redistribution pass), before
what's left is divided back up among the districts that trade it. Applies
uniformly to every good -- there's no per-good tax rate to author or keep
in sync as goods change."""

MARKET_BASELINE_ALLOCATION_FRACTION = 0.10
"""Of what's left after `CAPITOL_CUT_FRACTION`, this share of a good's
national pool is split *equally* across every district that trades it
(produces or imports it) regardless of how much any of them actually
produced -- a floor so even a district that made none of a good itself
still gets some. The remaining `1 - MARKET_BASELINE_ALLOCATION_FRACTION`
is split proportional to each trading district's share of *total*
national production value that day (`panem_sim.systems.economy.
_district_production_value`) -- a district that produces a lot of
everything gets more of everything, including goods it doesn't make
itself, the same way a real wealthy region can outbid a poor one for
imports."""

CRISIS_THRESHOLDS = [0.15, 0.35, 0.55, 0.75]
CRISIS_RECOVERY_DAYS = 3

AFFINITY_DECAY_FLOOR = 20
MEMORY_CAP_PER_NPC = 200
RETRIEVAL_K = 6

MEMORY_IMPORTANCE_MAX = 5
"""`Memory.importance` runs 1..5 (the sim writes 2 for ordinary events,
`panem_sim.systems.memory.HIGH_IMPORTANCE` = 4 and up never expire);
`panem_shared.embeddings.score_memory` normalises against this."""

MEMORY_RECALL_WEIGHT_SIMILARITY = 0.6
MEMORY_RECALL_WEIGHT_IMPORTANCE = 0.25
MEMORY_RECALL_WEIGHT_RECENCY = 0.15
"""How `panem_shared.embeddings.rank_memories` blends its three signals:
meaning dominates (that is the point of embedding at all), importance is
the strong tiebreak so a trivial but on-topic memory doesn't beat a
life-changing one, and recency nudges. Sum to 1.0."""

TALK_STAMINA_PER_HOUR = 12
NPC_REPLY_BASE_DELAY_S = 3
SOFTMAX_TEMPERATURE = 0.3
APPROACH_COOLDOWN_TICKS = 2
LOCATION_RADIUS_PX = 60
MAX_WORDS_REPLY = 90

LLM_REPLY_MAX_TOKENS = 120
"""Hard ceiling on generated tokens for dialogue replies. Since MAX_WORDS_REPLY
is 90 words (~110-120 tokens), capping generation at 120 tokens guarantees
generation time is bounded to <= 2.5 seconds on local hardware, keeping total
dialogue latency strictly under 10 seconds."""
LLM_REPLY_TEMPERATURE = 0.8
LLM_REPLY_FREQUENCY_PENALTY = 0.6
"""Penalizes tokens by how often they've already appeared in this request
(OpenAI-compatible field, honored by Lemonade's llama.cpp-backed server) --
the small local models this feature targets (`lemonade/README.md`'s
Profiles) fall into repeating the same phrase or the same memory almost
verbatim far more readily than a large hosted model, even with the
conversation's own prior turns as `history` right there in context."""
LLM_REPLY_PRESENCE_PENALTY = 0.4
"""Penalizes any token that has appeared at all, on top of `LLM_REPLY_
FREQUENCY_PENALTY` -- together they push the model off a topic (e.g. the
same memory) it has already spent a turn on, not just off exact repeated
wording."""
NPC_BACKGROUND_PROMPT_MAX_LEN = 240
"""An authored `NpcContent.backstory` can run up to 1500 characters (fine
for the `/resident profile` embed it's normally shown in), but every
dialogue reply resends the whole request header -- so the LLM's `[NPC]
... background` line gets only this many characters of it (truncated with
an ellipsis), enough to color a reply without dominating the prompt."""

MAX_HISTORY_ENTRIES_PER_REPLY = 3
"""`panem_shared.lore.match_history_entries` caps how many staff-authored
`PanemHistoryEntry` rows ride in a single dialogue request's `[HISTORY]`
block, even when more of them match the line being replied to -- keeps a
busy history table from crowding out `[MEMORIES]`/`[SPEAKER]` the way
`RETRIEVAL_K` already caps memories for the same reason."""

DISTRICT_LORE_PROMPT_MAX_LEN = 280
"""Same truncate-with-ellipsis budget as `NPC_BACKGROUND_PROMPT_MAX_LEN`,
for `district_lore.prompt_summary`'s `[SCENE] ... lore` line -- staff can
write as much district history/context as they like in the History tab,
but only this many characters of a condensed summary ever ride in a single
dialogue request, so it colors a reply without becoming the reply."""

MIN_WORDS_REPLY = 6
"""The floor `dialogue.generate_reply`'s length-matching clamps to -- a
one-word message ("Hey") shouldn't force the NPC down to a one-word reply,
just a short one."""
REPLY_LENGTH_RATIO = 2.0
"""How many words of reply per word of the message being replied to,
before clamping to `[MIN_WORDS_REPLY, MAX_WORDS_REPLY]` -- an NPC's line
should track how much the speaker just said, not sit at a flat cap
regardless of whether they were greeted with "hey" or given three
sentences of news."""

RELATIONSHIP_SUMMARY_MAX_WORDS = 120
"""The target length `dialogue.summarize_engagement`'s prompt asks for,
and the hard word-count this module truncates the LLM's answer to
defensively (mirroring `NPC_BACKGROUND_PROMPT_MAX_LEN`'s truncate-with-
ellipsis pattern) -- `RelationshipRow.summary` rides in every future
dialogue request's `[SPEAKER]` block for this pair, so it has to stay
short enough not to dominate the prompt the way an ever-growing transcript
would."""

TRANSPORT_GOOD_ID = "transport"
"""The one good every cross-district trip spends units of -- District
Six's own quota good (`data/districts/d6.yaml`) -- replacing the old
flat per-destination cash ticket (`train_ticket_d{N}`, one synthetic good
per district that never participated in real supply/demand at all).
Buying it at a district market like any other good, then spending it to
travel, means a district's access to travel is subject to the same
national redistribution (`CAPITOL_CUT_FRACTION`/`MARKET_BASELINE_
ALLOCATION_FRACTION`) as everything else -- a poor district can end up
with genuinely scarce, pricier tickets, not just a fixed toll."""
TRANSPORT_UNITS_PER_TRIP = 2
"""How many units of `TRANSPORT_GOOD_ID` one `/travel district:<id>` costs
-- covers the whole round trip (there and back) in one purchase, per "you
need to purchase 2 units of transportation to go anywhere and then back
home." A free route (`panem_bot.services.travel.is_free_route`/
`is_free_victor_route`) skips this entirely, same as it used to skip the
cash price."""
TRANSIT_TICKS = 4
"""Simulation-mode cross-district transit time -- Life-mode characters
always use `LIFE_MODE_TRANSIT_TICKS` instead (`panem_shared.travel`);
Story-mode characters skip transit entirely (no delay, no transport cost)."""
LIFE_MODE_TRANSIT_TICKS = 1
"""A flat, distance-independent 1 tick for a Life-mode character's
cross-district trip -- "traveling to other districts should always take
exactly one tick to travel regardless of what district they are going
to." Still spends `TRANSPORT_UNITS_PER_TRIP` like Simulation mode; only
the delay differs."""
AWAY_GRACE_DAYS = 18
"""In sim-days, not real ones -- at the default `TICK_INTERVAL_SECONDS`
(600s) and `TICKS_PER_DAY` (24), one sim-day is 4 real hours, so 18
sim-days is ~3 real days of grace before a missed shift while traveling
starts counting again. The original value of 3 sim-days (~12 real
hours) was too tight for asynchronous Discord play -- a player who logs
back in the next day would already have lost their job. Re-tune if your
`TICK_INTERVAL_SECONDS` differs from the default."""

TREASURY_BASE = 4000

STANCE_THRESHOLDS = [-60, -20, 20, 60]
STANCE_MIN_INTERACTIONS_EXTREME = 5
STANCE_PRICE_MOD = {
    "loves": 0.9,
    "likes": 0.95,
    "neutral": 1.0,
    "dislikes": 1.1,
    # "hates" is a refusal, not a multiplier (FR-ECO-3).
}

AFFINITY_FLOOR = -100
"""The worst a `RelationshipRow.affinity` is ever deliberately driven to
-- well past `STANCE_THRESHOLDS`' own `hates` cutoff (-60), so nothing
else (a later passing proximity nudge, a small reputation-style penalty)
could plausibly claw it back into a friendlier bucket for a long time.
Used by `relationships.crash_to_hated` (stealing from an NPC: `stealing.
apply_steal_outcome` -- "immediately lower to the lowest possible", not a
gradual decrement)."""

HOSTILE_ACTION_AFFINITY_PENALTY = 40
"""How hard a detected hostile roleplay action (spitting on, hitting,
attacking, or otherwise harming/annoying an NPC -- `panem_shared.
hostility.is_hostile_action`) knocks `RelationshipRow.affinity` down,
via `relationships.apply_affinity_delta`. Bigger than a passing `social.
py` proximity nudge (`AFFINITY_STEP`, 2) or even `REP_STEAL_CAUGHT_
VICTIM_PENALTY` (20) -- "significantly lower their opinion" reads as a
sharp, single-message hit, not a slow drift, and 40 alone is enough to
cross a full `STANCE_THRESHOLDS` bucket from most starting points."""

# Phase 0 additions not in the tunables table but referenced by name-length /
# validation rules spelled out in the spec (FR-CHR-2/7).
CHARACTER_NAME_MAX_LEN = 32
CHARACTER_APPEARANCE_MAX_LEN = 400
CHARACTER_BACKSTORY_MAX_LEN = 1500
CHARACTER_AGE_MIN = 12
CHARACTER_AGE_MAX = 89
JOB_TITLE_MAX_LEN = 80
"""Free-typed at character creation (`Character.job_title`), matches the
DB column width."""
CAPITOL_DISTRICT_ID = 0
PROXY_TAG_MIN_LEN = 1
PROXY_TAG_MAX_LEN = 12
AVATAR_URL_MAX_LEN = 512
AVATAR_URL_EXTENSIONS = (".png", ".jpg", ".jpeg", ".webp", ".gif")

PROXY_MESSAGE_MAX_LEN = 2000
SCENE_IDLE_ARCHIVE_HOURS = 24
NPC_APPROACH_INVITE_TAG_MATCH_REQUIRED = True

# Phase 1 addition: real, personality-rich NPCs (`data/npcs/*.yaml`) are
# Phase 3 content (Plan §11); Phase 1/2 seed this many minimal synthetic
# NPCs per district instead, so movement/needs/jobs/shopkeeper mechanics
# have bodies to act on. Falls within Plan §6.1's own "20-30 NPCs per
# district" range, so Phase 3 mostly enriches these rows rather than
# replacing them.
SYNTHETIC_NPCS_PER_DISTRICT = 23

# Phase 2 Milestone C (needs, FR-NDS-1/2/3) additions. Unlike the tunables
# above, these are *not* sourced from Spec §10 -- the spec document isn't
# available in this session, only the Plan's high-level description
# ("nightly living cost (bread/coal), hunger/health effects"). These are
# reasonable placeholder values, not the spec's actual numbers; revalidate
# against `panem-long-year-spec.md` §10 before relying on them.
NIGHTLY_LIVING_COST = 5
"""Money deducted once per day (Spec's abstraction for buying grain/coal);
NPCs pay the float equivalent, `NIGHTLY_LIVING_COST_NPC`."""
NIGHTLY_LIVING_COST_NPC = 5.0
HUNGER_MAX = 100.0
HUNGER_MIN = 0.0
HUNGER_INCREASE_UNMET = 15.0
"""Hunger gained on a night the living cost can't be paid. NPC-only as of
the Vitals tab feature -- see `HUNGER_PHASE_DECAY_MIN`/`MAX` for the player
path, which no longer piggybacks on the living-cost mechanic."""
HUNGER_DECREASE_MET = 10.0
"""Hunger lost on a night the living cost is paid. Still used by NPCs and
by the housing inn-stay perk ("a paid night's lodging includes a hearty
meal") -- the player passive-decay path no longer uses this either, per
the Vitals tab feature (eating a specific owned good is what relieves
hunger now, via `Good.hunger_value`)."""
HUNGER_PHASE_DECAY_MIN = 10.0
HUNGER_PHASE_DECAY_MAX = 20.0
"""Vitals tab feature: a Simulation character's `hunger` climbs by a
random amount in this range every sim-phase (`panem_sim.systems.needs`,
`simtime.TICKS_PER_PHASE` -- 4 times a day), independent of
`NIGHTLY_LIVING_COST`/money entirely. Uncapped, choice-driven eating from
inventory (`panem_shared.sustenance`) is what keeps this in check now,
not a once-a-day cooldown -- decay had to move to a faster, per-phase
cadence for that balance to hold."""
THIRST_PHASE_DECAY_MIN = 10.0
THIRST_PHASE_DECAY_MAX = 20.0
"""Mirrors `HUNGER_PHASE_DECAY_MIN`/`MAX` exactly, for `thirst`."""
COOK_BONUS_MULTIPLIER = 2.0
"""Landing the cook/bake minigame's timing window (Vitals tab feature,
`static/games/cook.js`/`bake.js`) doubles that good's `hunger_value` for
the eat that follows -- "increase replenish value by 100%." Missing
early or late means the base `hunger_value` only, never zero."""
SANITY_GAIN_PER_INTERACTION = 2.0
"""A small passive sanity gain alongside `FATIGUE_COST_PER_INTERACTION`'s
dock in `cogs/proxy.py`'s `_apply_rp_credit` -- "sending role play
messages... should replenish a little sanity each time." Same qualifying
gate (`shifts_svc.meets_rp_credit`), Simulation mode only, uncapped
repeats (bounded only by `SANITY_MAX`)."""
ENTERTAINMENT_SANITY_VALUES: dict[str, float] = {
    "minesweeper": 15.0,
    "snake": 12.0,
    "connect4": 18.0,
    "coinflip": 8.0,
    "poison": 8.0,
    "solitaire": 15.0,
}
"""Vitals tab feature: the Entertainment panel's six `/work` leisure
minigames (`static/games/*.js`), each crediting `sanity` by this flat
amount on completion -- win or lose, since the point is playing, not
winning. First-pass tuning values; the crime skill-check games (lockpick/
pickpocket/archery) are deliberately absent -- they stay tied to their
actual crime/jailbreak/poaching outcomes, not reused here."""
HEALTH_MAX = 100.0
HEALTH_MIN = 0.0
HEALTH_DECAY_HUNGER_THRESHOLD = 70.0
"""Above this hunger level, health starts to erode each night."""
HEALTH_DECAY_PER_NIGHT = 2.0
HEALTH_RECOVERY_PER_NIGHT = 3.0
"""Health regained on a night hunger stays below the decay threshold."""

VITALS_WARN_THRESHOLD_PERCENT = 25.0
VITALS_DANGER_THRESHOLD_PERCENT = 10.0
"""Vitals-widget/low-vitals-DM feature (`panem_sim.systems.needs`'s
`_vitals_crossing_events`, Home's own Meters panel). Both are read as
"percent remaining" -- `health`/`fatigue`/`sanity` already are that
(100=best), while `hunger`/`thirst` are inverted first (100=worst) so
one pair of thresholds covers all five meters uniformly. A meter
crossing *downward* through one of these between two needs-tick
snapshots fires a `VitalsLow` event exactly once for that crossing, never
repeatedly while it stays below -- see that function's own docstring."""

# Phase 2 Milestone C (jobs/shifts, FR-JOB-10) addition, same caveat as
# above: not sourced from Spec §10, a placeholder pending the real spec.
NPC_JOB_COMPLETION_PROB = 0.85
RP_CREDIT_MIN_CHARS = 120
"""FR-PRX-7: a proxied message at least this long, in a scene tagged for
the job's workplace, completes an open shift as if `/work` picked option 0."""

# Phase 2 Milestone D (markets/quotas/exports, FR-ECO-1/2/5/6/8/9) additions.
# Same caveat as the Milestone C tunables above: `panem-long-year-spec.md`
# §10 wasn't available in the session that built this, so these are
# reasonable placeholders, not the spec's real numbers -- revalidate before
# relying on them. There's also no real per-good consumption model (nothing
# tracks a character/NPC eating bread or burning coal), so demand is a flat
# per-capita rate against `District.population_base`, not derived from
# actual need -- a much cruder stand-in for FR-ECO-1's demand side than the
# supply side (real completed-shift/NPC-job output) gets.
MARKET_DEMAND_PER_CAPITA = 0.01
"""Daily demand for each good a district produces or imports, per person
of `population_base` -- e.g. 8000 population -> 80 units/day baseline."""
MARKET_SUPPLY_FLOOR = 0.01
"""Supply is clamped to at least this before dividing by it in the price
formula, so a district producing literally nothing today doesn't divide
by zero -- reads as "effectively empty shelves", not an error."""
MARKET_MINIMUM_STOCK: dict[str, float] = {
    "livestock": 3.0,  # meat (Meats)
    "grain": 3.0,  # grain (Grain)
    "fish": 3.0,  # seafood (Seafood)
    "produce": 3.0,  # fruits/drinks (Fruits/Drinks)
    "medicine": 1.0,  # medicine (Medicine)
    # Display name aliases:
    "meat": 3.0,
    "meats": 3.0,
    "seafood": 3.0,
    "fruit": 3.0,
    "fruits": 3.0,
    "fruits/drinks": 3.0,
}
"""Minimum daily stock guaranteed at district markets per sim day for
essential goods (minimum of 3 meat, grain, seafood, and fruits/drinks, and
at least 1 medicine). Prevents empty shelves for basic sustenance and medical
needs regardless of daily production or export fluctuations."""


ACTIVE_PLAYER_WINDOW_SIM_DAYS = 42
""""Interacted within the past real-life week" for the active-player
demand model below -- at the default `TICK_INTERVAL_SECONDS` (600s) and
`TICKS_PER_DAY` (24), one sim-day is 4 real hours, so 42 sim-days is 7
real days. Re-tune if your `TICK_INTERVAL_SECONDS` differs from the
default (same caveat as `AWAY_GRACE_DAYS`)."""
ACTIVE_PLAYER_DEMAND_PER_CAPITA = 1.0
"""Daily demand for a good, per active player (one who has worked a shift
or sent a proxied message within `ACTIVE_PLAYER_WINDOW_SIM_DAYS`) in a
district that needs it -- replaces `MARKET_DEMAND_PER_CAPITA`'s flat
`population_base` rate once a district has any active-player signal at
all (falls back to the old population-based rate for an all-NPC district
with nobody active yet, so its market doesn't go to zero)."""
DISTRICT_IMPORT_DEMAND_WEIGHT = 2.0
"""A district demands a good it *imports* more than one it produces
itself (Capitol wants a lot of luxury goods, D12 wants a lot of grain,
neither produces much of what it's short on) -- multiplies the per-capita
demand rate above for a district's `imports`; `produces` goods use a
1.0 baseline weight. A crude stand-in for real per-good/per-district
consumption modeling (see README's "Notes on the job system rework")."""
QUOTA_MET_FAVOR_DELTA = 2.0
QUOTA_MISSED_FAVOR_DELTA = 3.0
"""`capitol_favor` change at month-end (FR-ECO-5); missing costs more
favor than meeting it gains, matching the Capitol's asymmetric leverage
over districts -- the exact numbers are still a guess pending the spec."""
SHOPKEEPER_FLOAT_TARGET = 200.0
"""Seeded onto a shopkeeper NPC's `Npc.float_target` at world-seed time
(Milestone D's shopkeeper jobs, e.g. `hob_trader`) -- otherwise every NPC
defaults to a 0 float and `economy.py`'s nightly top-up would never have
anything to actually top up."""

# Phase 2 Milestone D (illicit markets, FR-ECO-4) addition. `Location.illicit`
# already existed in the content schema (e.g. District 12's "hob") but was
# unused until this milestone wires it up. Full escalation (feeding a
# district-wide peacekeeper crackdown) needs the crisis system, which is
# still a no-op stub -- this only applies a per-transaction consequence to
# whoever got caught, not to the district at large.
MARKET_ILLICIT_DETECTION_PROB = 0.1
MARKET_ILLICIT_FINE = 30
MARKET_ILLICIT_JAIL_TICKS = 12

# Reputation system extension: reputation used to move only from `/work`'s
# win/lose result (`+1`/`0`). These add a miss penalty, win/loss-streak
# bonuses/penalties, a periodic relationship-based nudge, and an
# illicit-market-catch penalty. No spec document defines these numbers --
# they're reasonable placeholders, same caveat as the Milestone C/D blocks
# above.
REP_MISS_PENALTY = 2
"""Reputation lost when a shift is marked MISSED (never worked, not
excused) -- `panem_sim.systems.jobs._resolve_missed_shifts`. EXCUSED and
COMPLETED shifts don't touch reputation at all."""
REP_STREAK_LEN = 3
"""How many `/work` wins (or losses) in a row before the streak
bonus/penalty below kicks in, and again every further multiple of this
many -- an occasional loss stays reputation-neutral (matching the
request), but a real losing streak starts costing reputation, and a real
winning streak starts paying extra on top of the flat +1/win."""
REP_STREAK_BONUS = 1
REP_STREAK_PENALTY = 1
REP_RELATIONSHIP_CHECK_INTERVAL_DAYS = 7
"""How often (in sim-days) `panem_sim.systems.reputation` re-scores a
character's reputation from their NPC relationships -- weekly, not every
tick, so a single good/bad interaction doesn't spike reputation."""
REP_RELATIONSHIP_DELTA = 1.0
"""Reputation change per relationship classified "good" (affinity at or
above `STANCE_THRESHOLDS`' likes cutoff) or "bad" (at or below the
dislikes cutoff) at each periodic check -- reuses the same thresholds
`social.py` already classifies `Stance` with, rather than inventing a
second affinity scale."""
REP_ILLICIT_CAUGHT_PENALTY = 15
"""Reputation lost on top of the existing fine/jail/peacekeeper-pressure
consequence when an illicit-market trade gets caught
(`panem_shared.market._apply_illicit_consequence`)."""

# Housing system: houses/apartments/inns, procedurally seeded per district
# (no hand-authored YAML content -- `panem_sim.world.seed_properties`).
# No spec document defines any of this; same placeholder caveat as the
# other non-spec-sourced blocks above.
HOUSE_BASE_PRICE_BY_TIER: dict[str, float] = {
    "apprentice": 500.0,
    "novice": 1_200.0,
    "journeyman": 2_500.0,
    "master": 5_000.0,
    "expert": 10_000.0,
}
"""A house's base purchase price before district/mastery/reputation
modifiers (`panem_bot.services.housing.quoted_price`), keyed by the
`JobLevel` tier it's gated to."""
APARTMENT_UNIT_BASE_PRICE = 800.0
"""Buying out a single vacant apartment unit -- not tier-gated."""
APARTMENT_UNIT_BASE_RENT = 40.0
"""Listed rent for a vacant apartment unit before any landlord repricing."""
INN_BASE_NIGHTLY_PRICE = 15.0
"""What a night at an NPC-run inn costs before any owner repricing --
covers lodging (fatigue restoration) and food (hunger reduction) both."""

HOUSES_PER_TIER_PER_DISTRICT = 3
APARTMENT_COMPLEXES_PER_DISTRICT = 2
APARTMENT_UNITS_PER_COMPLEX = 6
INNS_PER_DISTRICT = 1

HOUSING_MASTERY_PRICE_STEP = 0.05
"""A listing's price shifts by this fraction per job-level difference
between buyer and seller -- a buyer two levels above the seller pays
`1 - 2*0.05 = 0.9`x, one two levels below pays `1.1`x. Applies to houses,
apartment-complex buyouts, and inns alike (`panem_bot.services.housing.
quoted_price`) -- an NPC seller's level defaults to a house's own tier
(parity at a matched buy), or the buyer's own level for untiered
apartments/inns (parity always, until a real player-to-player resale
introduces a genuine gap)."""
HOUSING_REPUTATION_PRICE_STEP = 0.002
"""Houses only, on top of the mastery step: `1 - reputation *
HOUSING_REPUTATION_PRICE_STEP`, clamped to `HOUSING_PRICE_MULT_*` --
"better price on houses with better reputation in your district.\""""
HOUSING_PRICE_MULT_MIN = 0.5
HOUSING_PRICE_MULT_MAX = 2.0
"""Clamp on the combined mastery/reputation/district price multiplier --
keeps a very high reputation or a very lopsided mastery gap from making a
listing free or absurdly expensive."""
HOUSING_DISTRICT_UNREST_PRICE_WEIGHT = 0.3
HOUSING_DISTRICT_FAVOR_PRICE_WEIGHT = 0.02
"""How much a district's `unrest` (depresses prices) and `capitol_favor`
(raises them) shift `Property.suggested_price` in the daily refresh
(`panem_sim.systems.housing`) -- "the sim suggests prices that balance
with the economy," reusing `DistrictState` fields already tracked for
other systems rather than a new housing-specific economic indicator."""

FATIGUE_MAX = 100.0
FATIGUE_MIN = 0.0
FATIGUE_COST_PER_WORK = 8.0
"""Docked per `/work` resolution (`panem_shared.shifts.
apply_shift_outcome`) -- working a shift multiple times in one day (the
once-per-tick multi-work feature) drains fatigue proportionally more."""
FATIGUE_COST_PER_INTERACTION = 3.0
"""Docked per qualifying proxied RP message (`panem_bot.cogs.proxy`,
gated on the same length check as RP-credit shift completion so a
one-word message doesn't drain it)."""
FATIGUE_RESTORE_OWNED_HOME = 90.0
"""Fatigue restored automatically at the midnight sim-day rollover
(`panem_sim.systems.needs`, via `panem_shared.housing.
apply_nightly_fatigue_restoration`) for a character who owns their home
(`Property.kind == HOUSE`) -- no button to click anymore, "people don't
need to click a button to sleep." The best rest available, in the same
ballpark as a full night of the old manual `/sleep` in a bed (`simtime.
TICKS_PER_PHASE` ticks at the old 15.0/tick rate)."""
FATIGUE_RESTORE_APARTMENT = 75.0
"""Same nightly restoration, for a character leasing an apartment -- a
real bed, just not fully their own, so a notch below owning."""
FATIGUE_RESTORE_INN = 60.0
"""Same nightly restoration, for a character with no fixed home who paid
for a night at an inn that same sim-day (`Character.last_inn_stay_tick`,
`/housing inn-stay`) -- a decent bed for the night, less restorative than
a real home."""
FATIGUE_RESTORE_HOMELESS = 25.0
"""Same nightly restoration, for a character with no bed at all --
mirrors the old `/sleep`-on-the-ground halved rate."""
FATIGUE_EXHAUSTION_THRESHOLD = 20.0
"""If fatigue is still at or below this at the nightly needs check, the
character passes out from exhaustion (`panem_shared.exhaustion.
apply_passed_out`) rather than taking a health hit -- `PASSED_OUT_
DEFAULT_TICKS` below is how long for, until staff change the live
value."""
PASSED_OUT_DEFAULT_TICKS = 12
"""Seed value for the `ExhaustionSettings` singleton row on first
migrate -- staff can change the live value afterward with `/staff
exhaustion set-duration`; this constant is never read again once that
row exists (same pattern as `ENGAGEMENT_DEFAULT_IDLE_TIMEOUT_MINUTES`).
Also the in-memory fallback if the row is somehow missing. Half a
sim-day (`TICKS_PER_DAY` is 24) -- long enough to be a real consequence,
not a second jail sentence."""

# Housing: mortgages (financed purchases + refinancing against equity),
# auctions, and foreclosure. Same "no spec, reasonable placeholder" caveat.
MORTGAGE_DOWN_PAYMENT_PCT = 0.2
MORTGAGE_INTEREST_RATE = 0.1
"""A flat surcharge on the financed amount at origination, not compounding
interest -- the simplest thing still recognizably a mortgage."""
MORTGAGE_TERM_TICKS_DEFAULT = TICKS_PER_DAY * 90
"""90 sim-days of installments."""
MORTGAGE_PAYMENT_INTERVAL_TICKS = TICKS_PER_DAY
"""One installment/maintenance charge per sim-day."""
MORTGAGE_MAX_LTV = 0.8
"""Loan-to-value cap for `/housing refinance` -- total `mortgage_principal`
can never exceed this fraction of the property's current listed value."""
MORTGAGE_MISSES_TO_FORECLOSE = 3
"""Consecutive missed installments (a real mortgage, or an inn's daily
maintenance -- same field, same loop, see `Property`'s docstring) before
`panem_sim.systems.housing` repossesses the property and auctions it off."""
RENT_MISSES_TO_EVICT = 3
INN_DAILY_MAINTENANCE_COST = 5.0
"""Set on `Property.mortgage_payment` when a player buys an inn --
`mortgage_principal` stays `0` for an inn (there's nothing to pay off,
maintenance recurs forever), only `mortgage_payment`/`mortgage_next_due_
tick`/`mortgage_missed_payments` are meaningful."""
AUCTION_DURATION_TICKS_DEFAULT = TICKS_PER_DAY * 3
"""How long a `PropertyAuction` (voluntary or foreclosure) stays open for
bids before `panem_sim.systems.housing` resolves it."""

# NPC engagements: group RP threads with one or more NPCs, plus NPCs
# occasionally chatting with each other unprompted.
ENGAGEMENT_DEFAULT_IDLE_TIMEOUT_MINUTES = 30
"""Seed value for the `EngagementSettings` singleton row on first migrate
-- staff can change the live value afterward with `/staff engagement
set-timeout`; this constant is never read again once that row exists."""
ENGAGEMENT_IDLE_CHECK_INTERVAL_MINUTES = 5
"""How often `EngagementCog`'s background task scans open engagements for
`last_message_at` past the current timeout, mirroring `SceneCog.
archive_idle_scenes`'s own `tasks.loop` cadence pattern."""
CHARACTER_APPROVAL_POLL_INTERVAL_MINUTES = 2
"""How often `CharacterCog`'s background task scans for `PENDING`
characters with no `approval_notified_at` yet -- the web dashboard
(`panem_api.dashboard_routes`) creates characters directly via a DB write
with no bot token of its own to post the staff-approval embed, so this is
what actually gets a dashboard-created application announced. A Discord-
created character (`/character create`) posts and stamps this inline,
same tick -- this task only ever picks up the dashboard's, same mirror-
the-idle-timeout-task cadence pattern as `ENGAGEMENT_IDLE_CHECK_INTERVAL_
MINUTES`."""
ENGAGEMENT_MAX_PARTICIPANTS = 5
"""`/engage start` has no true variadic argument (Discord slash commands
don't support one), so participants are `ENGAGEMENT_MAX_PARTICIPANTS`
individually autocompleted, optional slots (`participant_1` required, the
rest optional) rather than one free-text field."""
ENGAGEMENT_HISTORY_WINDOW = 10
"""Rolling window of recent `SceneMessage` rows (player lines and NPC replies)
fed into the LLM as dialogue context. Capping this at 10 turns guarantees prompt
evaluation completes in ~2-4s on local hardware, ensuring total response time is
strictly under the 10-second non-negotiable limit even during active group scenes."""
ENGAGEMENT_HISTORY_HARD_CAP = ENGAGEMENT_HISTORY_WINDOW
"""Legacy alias matching `ENGAGEMENT_HISTORY_WINDOW` for backward compatibility."""
NPC_NAME_MATCH_MIN_LEN = 3
"""In a multi-participant engagement, an NPC only replies to a message
naming them -- but matching a first/last name shorter than this many
characters (e.g. "Al") risks firing on an unrelated word that happens to
contain it, so a name below this length is skipped as a match candidate
(the NPC just won't be addressable by that name alone in a crowd; a
longer name-part still works)."""
NPC_CHATTER_CHANCE_PER_TICK = 0.01
"""Per (district, location) with 2+ co-located, unengaged NPCs, the
per-tick odds `panem_sim.systems.npc_chatter` rolls for a short,
unprompted NPC-to-NPC conversation -- "not happen particularly often"."""
NPC_CHATTER_MIN_LINES = 2
NPC_CHATTER_MAX_LINES = 4
"""A random NPC-NPC exchange runs this many lines total, alternating
speakers -- "should only last a few messages"."""

POACH_DETECTION_PROB = 0.1
POACH_FINE = 30
POACH_JAIL_TICKS = 12
POACH_REP_PENALTY = 15
"""Illegal hunting/gathering at a district's outskirts -- the coping
mechanism for a national good allocation (`panem_sim.systems.economy`'s
redistribution) too thin to live on. Mirrors `MARKET_ILLICIT_DETECTION_
PROB`/`MARKET_ILLICIT_FINE`/`MARKET_ILLICIT_JAIL_TICKS`/`REP_ILLICIT_
CAUGHT_PENALTY` exactly -- getting caught poaching is no better or worse
than getting caught at an illicit market stall."""
POACH_YIELD_QTY = 1
"""Units of `POACH_GOOD_ID` a successful, uncaught attempt yields --
deliberately modest (an /work shift's `PLAYER_SHIFT_OUTPUT_QTY` is the
same order of magnitude), so poaching supplements a short market
allocation rather than replacing it outright."""
POACH_GOOD_ID = "wild_game"
"""What a poaching attempt actually brings home -- a single good, not
whichever legal good the district happens to produce/import, since
poaching game at the outskirts (at night, the only time the outskirts
can be reached at all -- `panem_shared.travel.check_can_travel`) is a
different thing from working a district's own supply chain. `goods.yaml`
gives it a higher `hunger_value` than any good sold in an ordinary
district market -- the whole point of risking a poaching run over just
buying dinner."""
POACH_ARCHERY_BASE_SUCCESS = 0.6
"""The RNG-fallback stand-in for the archery minigame's own "3+ hits out
of 5 arrows in 30 seconds" win condition -- used when no Activity is
configured or the player hits Skip (a single roll instead of simulating
five shots), and doubles as `poach_difficulty()`'s cosmetic client-side
sizing input, the same way `STEAL_FROM_*_BASE_SUCCESS` feeds both
`roll_and_apply_steal` and `steal_difficulty`."""

JAIL_PRIOR_TICKS_PER_COUNT = 6
"""Extra jail ticks added to a base sentence per prior jailing
(`Character.jail_count`) -- `panem_bot.services.jail.commit_to_jail`,
shared by every illicit-consequence path (market, poaching, illicit
work, stealing) so repeat offenders serve consistently longer."""
BAIL_BASE_COST = 40
BAIL_COST_PER_REMAINING_TICK = 3
"""`/bail`'s price: a flat base plus this much per tick still left on
the sentence at the moment of paying -- bailing out early costs more
than waiting it out almost the whole way."""
LOCKPICK_MAX_TRIES = 3
LOCKPICK_BASE_SUCCESS_PROB = 0.55
LOCKPICK_DIFFICULTY_PER_TICK = 0.01
LOCKPICK_MIN_SUCCESS_PROB = 0.05
"""`/lockpick`: up to `LOCKPICK_MAX_TRIES` probability-roll attempts per
jailing, odds fixed at `Character.jail_sentence_ticks`' length (not the
counting-down `jailed_until_tick`) so difficulty doesn't ease up near
release -- `LOCKPICK_BASE_SUCCESS_PROB` minus `LOCKPICK_DIFFICULTY_PER_
TICK` per sentence tick, floored at `LOCKPICK_MIN_SUCCESS_PROB` so a very
long sentence is hard, never literally unpickable."""

ILLICIT_HEAT_PER_SHIFT = 8.0
ILLICIT_HEAT_PER_LOSS = 25.0
"""Per-character peacekeeper suspicion (`Character.illicit_heat`) added
by working an illicit job (`Character.job_is_illicit`) -- a real minigame
loss attracts much more attention than a clean or skipped shift, per
spec."""
ILLICIT_HEAT_ARREST_THRESHOLD = 100.0
ILLICIT_HEAT_RECOVERY_DAYS = 3
"""Heat decays back toward 0 over this many days absent new illicit
shifts (`panem_sim.systems.crisis`), mirroring `peacekeeper_pressure`'s
own decay-to-baseline right next to it."""
ARREST_EVASION_BASE_PROB = 0.5
"""Odds of talking/slipping your way out once `illicit_heat` clears
`ILLICIT_HEAT_ARREST_THRESHOLD` -- scaled down further under an active
district crackdown (`DistrictState.crackdown_until_tick`)."""
ILLICIT_ARREST_FINE = 40
ILLICIT_ARREST_JAIL_TICKS = 16
ILLICIT_ARREST_REP_PENALTY = 20
"""The consequence of losing the arrest-evasion roll -- a heavier fine/
sentence/reputation hit than a single illicit-market catch
(`MARKET_ILLICIT_*`), since this only fires after heat has already
built up across multiple illicit shifts."""

STEAL_FROM_NPC_BASE_SUCCESS = 0.6
STEAL_FROM_PLAYER_BASE_SUCCESS = 0.4
"""A player target is a harder mark than an NPC -- more likely to
notice, matching the spec's own "different levels of difficulty"
framing without needing a full per-target skill rating."""
STEAL_ALERT_PROB = 0.5
"""On a failed steal, the odds the mark actually notices at all -- the
rest of the time it's a clean, consequence-free miss."""
STEAL_ESCAPE_BASE_PROB = 0.5
"""Once alerted, the odds of getting away before peacekeepers catch up."""
STEAL_LOOT_GOOD_IDS = ("pilfered_valuables", "stolen_jewelry")
"""What a successful `/steal` lifts off the mark -- a random pick from
here, `STEAL_LOOT_QTY` units, `category: "stolen"` in `goods.yaml` so it
only ever trades at a fence (`blackmarket.resolve_good`), never the
legal market. Pickpocketing a person yields smaller personal items than
breaking into their house does (`BURGLE_LOOT_GOOD_IDS`)."""
STEAL_LOOT_QTY = 1
STEAL_FINE = 25
STEAL_JAIL_TICKS = 14
REP_STEAL_CAUGHT_GENERAL_PENALTY = 10
"""Always applied when caught stealing -- "word gets around the
district", independent of who the victim was."""
REP_STEAL_CAUGHT_VICTIM_PENALTY = 20
"""An additional `RelationshipRow.affinity` hit with the specific NPC
victim, on top of the general reputation penalty above -- stealing from
a player has no equivalent relationship row to dock (Spec §6's model
only covers NPC standing)."""

BURGLE_BASE_SUCCESS = 0.35
"""A flat harder tier than either `/steal` target -- there's no owner
physically present to read a "same location" precision off, so
difficulty stands in for that missing signal instead."""
BURGLE_LOOT_GOOD_IDS = (
    "stolen_furniture",
    "stolen_jewelry",
    "stolen_silverware",
    "stolen_heirlooms",
)
"""What a successful `/burgle` carries out of the house -- a random pick
from here, `BURGLE_LOOT_QTY_RANGE` units, same `category: "stolen"`
fence-only sale restriction as `STEAL_LOOT_GOOD_IDS`. Pricier goods on
average than the pickpocket pool (`stolen_heirlooms` alone outvalues
anything `/steal` can turn up) -- breaking into a house is a bigger risk
than lifting a wallet, so it pays out in kind."""
BURGLE_LOOT_QTY_RANGE = (1, 2)

SHIPMENT_SPAWN_CHANCE_PER_TICK = 0.03
"""Per district with a `LocationKind.STATION` location and no shipment
currently sitting there, the per-tick odds `panem_sim.systems.shipments`
rolls to spawn one -- a bit more often than `NPC_CHATTER_CHANCE_PER_TICK`
since this is meant to be a noticeable, semi-regular opportunity ("various
shipments... throughout the days"), not backdrop flavor."""
SHIPMENT_WINDOW_TICKS = 8
"""How long a spawned shipment sits before peacekeepers clear it
untouched -- a bit longer than `simtime.TICKS_PER_PHASE` (6), so a
shipment that arrives late in a phase is still catchable early in the
next one."""
SHIPMENT_LOOT_GOOD_IDS = (
    "contraband_weapons",
    "forbidden_literature",
    "smuggled_luxuries",
    "counterfeit_papers",
    "stolen_jewelry",
    "stolen_furniture",
    "stolen_silverware",
    "stolen_heirlooms",
    "pilfered_valuables",
)
"""What a spawned shipment is carrying -- a random pick, `SHIPMENT_LOOT_
QTY_RANGE` units. Blends the four real `category: "contraband"` goods
(the same ones any district's `illicit_produces` might already trade,
here just as cargo passing through -- sellable at a fence only where that
good is actually listed, not everywhere) with the `category: "stolen"`
loot pool `STEAL_LOOT_GOOD_IDS`/`BURGLE_LOOT_GOOD_IDS` already draw from
(always fence-sellable anywhere, per `blackmarket.resolve_good`). A
contraband-good shipment hit somewhere that good isn't locally traded is
by design: you got something, now go find the right fence for it."""
SHIPMENT_LOOT_QTY_RANGE = (1, 3)
SHIPMENT_BASE_SUCCESS = 0.45
"""Between `BURGLE_BASE_SUCCESS` (0.35) and pickpocketing an NPC (0.6) --
a guarded shipment is a harder mark than a random pocket, but a more
exposed one than a locked, empty house."""
SHIPMENT_ALERT_PROB = 0.6
"""Higher than `STEAL_ALERT_PROB` (0.5) -- peacekeepers are actively
watching the cargo, not just a bystander who might notice."""
SHIPMENT_ESCAPE_BASE_PROB = 0.45
"""Lower than `STEAL_ESCAPE_BASE_PROB` (0.5) -- guards posted on a
shipment react faster than a lone mark giving chase."""
SHIPMENT_FINE = 40
SHIPMENT_JAIL_TICKS = 18
SHIPMENT_HEALTH_PENALTY = 15.0
"""Getting caught here means getting roughed up by the guards, not just
fined and marched off -- `Character.health` takes this hit on top of the
usual fine/jail/reputation consequence, floored at 0 like every other
`health` write in this codebase."""
REP_SHIPMENT_CAUGHT_PENALTY = 15
SHIPMENT_PRESSURE_DELTA = 0.05
"""Mirrors `stealing.STEAL_PRESSURE_DELTA`/`poaching.PEACEKEEPER_PRESSURE_
DELTA` exactly -- same placeholder-weighting caveat those already carry."""

CRACKDOWN_DEFAULT_DURATION_TICKS = 48
CRACKDOWN_PRESSURE_DELTA = 0.3
"""`/staff district crackdown`'s default window and the immediate
`peacekeeper_pressure` spike it applies on top of setting `DistrictState.
crackdown_until_tick` -- `panem_sim.systems.crisis` relaxes the pressure
back toward baseline once the window passes, same as any other bump."""
CRACKDOWN_DETECTION_MULTIPLIER = 1.6
"""While a crackdown is active, every illicit-activity detection
probability (market/black-market catches, illicit-work arrest evasion,
stealing/burglary) scales by this factor -- "bad" (get-caught) odds
multiply up, "good" (succeed/escape) odds divide down, both clamped to
stay valid probabilities."""

# ---------------------------------------------------------------- RP modes

MODE_SWITCH_COOLDOWN_DAYS = 3
"""Real (wall-clock) days, not sim-days -- `panem_shared.rp_modes` is the
first place in this codebase to gate on `datetime` rather than ticks,
since a mode switch has to stay available even if the sim process is
down. `Character.rp_mode_changed_at` being `None` (never switched) never
triggers this -- the cooldown only starts counting from the first real
switch."""
CRIME_TOGGLE_COOLDOWN_DAYS = 1
"""Same real-day gate as `MODE_SWITCH_COOLDOWN_DAYS`, for a Life-mode
character's `/character crime` toggle."""

# ------------------------------------------------------------- Sim needs

THIRST_MAX = 100.0
THIRST_MIN = 0.0
THIRST_INCREASE_PER_DAY = 15.0
"""Applied nightly (`panem_sim.systems.needs`, Simulation mode only) when
`Character.last_drank_tick` isn't today's sim-day -- same shape as
`HUNGER_INCREASE_UNMET`."""
THIRST_RELIEF_PER_DRINK = 60.0
"""`/drink`'s immediate relief, subtracted from `thirst` (floored at
`THIRST_MIN`)."""
HEALTH_DECAY_THIRST_THRESHOLD = 70.0
HEALTH_DECAY_PER_NIGHT_THIRST = 2.0
"""Mirrors `HEALTH_DECAY_HUNGER_THRESHOLD`/`HEALTH_DECAY_PER_NIGHT`
exactly, as an additive branch alongside it (not a replacement) -- a
character can be docked for hunger *and* thirst *and* low sanity the
same night, each independently."""

SANITY_MAX = 100.0
SANITY_MIN = 0.0
SANITY_DECREASE_PER_DAY = 15.0
"""Applied nightly when `Character.last_entertained_tick` isn't today's
sim-day -- inverted direction from thirst (sanity's "bad" end is low,
matching `fatigue`'s own 100=best/0=worst scale)."""
SANITY_RELIEF_PER_ENTERTAIN = 60.0
"""`/entertain`'s immediate relief, added to `sanity` (capped at
`SANITY_MAX`)."""
HEALTH_DECAY_SANITY_THRESHOLD = 30.0
HEALTH_DECAY_PER_NIGHT_SANITY = 2.0

EAT_COST = 5
DRINK_COST = 5
ENTERTAIN_COST = 5
"""Same scale as `NIGHTLY_LIVING_COST` -- `/eat`/`/drink`/`/entertain`
are Simulation-mode-only, once-per-sim-day actions (`last_ate_tick`/
`last_drank_tick`/`last_entertained_tick`, the same `tick //
TICKS_PER_DAY` cooldown idiom `last_steal_tick` uses against
`TICKS_PER_PHASE`) that spend a small amount of money to relieve the
matching meter on demand, on top of (not instead of) hunger's existing
passive nightly resolution and thirst/sanity's own passive decay."""
EAT_RELIEF = 60.0
"""Mirrors `THIRST_RELIEF_PER_DRINK`/`SANITY_RELIEF_PER_ENTERTAIN` for
symmetry, subtracted from `hunger` (floored at `HUNGER_MIN`) -- purely a
proactive convenience on top of hunger's own existing money-gated
nightly mechanic, which is unchanged."""

# --------------------------------------------------------------- Trading

TRADE_OFFER_EXPIRY_MINUTES = 60
"""A `/trade offer` left un-answered this long auto-expires (`Trade.status
= "expired"`) -- mirrors `EngagementSettings.idle_timeout_minutes`'s
reasoning: an offer sitting in someone's DMs forever would otherwise stay
"pending" indefinitely, blocking a fresh offer between the same two
characters."""
TRADE_EXPIRY_CHECK_INTERVAL_MINUTES = 5
"""Same cadence as `ENGAGEMENT_IDLE_CHECK_INTERVAL_MINUTES` -- how often
the bot's `tasks.loop` scans for trades past `TRADE_OFFER_EXPIRY_MINUTES`."""

# ----------------------------------------------------------------- Hobbies

MAX_HOBBIES_PER_CHARACTER = 3

HOBBY_LEVEL_SESSION_THRESHOLDS: dict[str, int] = {
    "apprentice": 0,
    "novice": 10,
    "journeyman": 30,
    "master": 60,
    "expert": 100,
}
"""Cumulative `CharacterHobby.sessions_played` (successful sessions only)
needed to reach each `JobLevel` -- hobbies reuse that same 5-rung ladder
(`panem_shared.hobby_levels`) rather than a bespoke one, scaled down from
`JOB_LEVEL_SHIFT_THRESHOLDS` since a hobby is played far more casually
than a shift job."""

HOBBY_TOOL_SUCCESS_BONUS = 0.15
"""Added to the timing minigame's base success probability while the
character owns at least one unit of that hobby's `tool_good_id`."""
HOBBY_LEVEL_SUCCESS_BONUS: dict[str, float] = {
    "apprentice": 0.0,
    "novice": 0.05,
    "journeyman": 0.10,
    "master": 0.15,
    "expert": 0.20,
}
"""Added on top of the base + tool bonus, by hobby mastery level."""
HOBBY_BASE_SUCCESS = 0.55
HOBBY_SESSION_COOLDOWN_TICKS = 2
"""Minimum ticks between one character's hobby sessions (any hobby) --
short enough to play a few times a sim-day, long enough to stop a single
player from farming one hobby's drop table every tick."""
HOBBY_RARE_CHAIN_CHANCE = 0.04
"""Flat chance a *successful* session starts `Hobby.rare_find_chain`
instead of rolling the normal `drops` table -- skipped outright if the
character already has an active chain of that kind."""

# ----------------------------------------------------------------- Museum

MUSEUM_PRESETS = ("by_wing", "by_rarity", "by_hobby", "alphabetical", "by_date")

# -------------------------------------------------------- Personal events

LOST_ITEM_CHAIN_EXPIRY_DAYS = 7
"""A `lost_item` chain abandoned (never investigated/delivered) this many
in-world days after it started auto-expires (`EventChainStatus.EXPIRED`)
-- `panem_bot.cogs.events`'s lifecycle loop sweeps for these once a day."""
LOST_ITEM_INVESTIGATE_CANDIDATES = 3
"""How many district NPCs `panem_shared.personal_events.investigate`
samples before picking the "likely owner" -- weighted toward an NPC
sharing a trait with the item's flavor where one exists, otherwise
uniform, so the clue is never perfectly deterministic from the item alone."""
LOST_ITEM_REWARD_MONEY = 25
LOST_ITEM_REWARD_REPUTATION = 5.0
LOST_ITEM_REWARD_AFFINITY = 15
"""Added to the delivering character's `RelationshipRow.affinity` with the
NPC the item belonged to, via `panem_shared.relationships.apply_affinity_
delta` -- comfortably past a single ordinary interaction's usual swing,
since returning a lost keepsake is a genuinely kind, memorable act."""

# --------------------------------------------------------- Global events

GLOBAL_EVENT_DEFAULT_DURATION_TICKS = TICKS_PER_DAY
"""`/staff event create`'s default window when staff don't specify one --
a full in-world day, long enough to span every phase once."""
GLOBAL_EVENT_TICKET_REWARD_TOP = 3
GLOBAL_EVENT_TICKET_REWARD_PARTICIPANT = 1
"""`event_ticket` (`data/goods.yaml`) granted on `/staff event conclude`:
the single highest `GlobalEventEntry.score` gets the top reward, every
other character with at least one recorded attempt gets the participation
reward -- a Jacob's-Contest-style "show up and you still get something,
place well and you get more"."""
GLOBAL_EVENT_MONEY_REWARD_TOP = 60
GLOBAL_EVENT_MONEY_REWARD_PARTICIPANT = 10

# ------------------------------------------------------------------ Weather

WEATHER_DAILY_INCLEMENT_CHANCE = 0.12
"""Flat daily-per-district chance of rolling an inclement (severity-rated)
event on a day that isn't already under one -- Spec: "no more than one
weather event will happen per day" and, separately, "limited to once an
in-game week max" for anything other than rain/snow (`WEATHER_EVENT_
MIN_GAP_DAYS` enforces the latter)."""
WEATHER_EVENT_MIN_GAP_DAYS = 7
WEATHER_RAIN_SNOW_CHANCE = 0.35
"""Independent of `WEATHER_DAILY_INCLEMENT_CHANCE` -- plain rain/snow has
no severity rating and can still happen on a day an inclement event was
just rolled (Spec only caps *inclement* events at one/day), falling back
to whichever of rain/snow matches the day's season (snow in winter, rain
otherwise)."""
WEATHER_SEVERITY_WEIGHTS: dict[int, float] = {1: 40, 2: 25, 3: 15, 4: 10, 5: 7, 6: 3}
"""Relative weight per category 1-6 once an inclement roll succeeds --
"the higher the number, the worse it is, and the rarer it is to happen"."""
WEATHER_DURATION_TICKS_RANGE = (1, 18)
"""Spec: "can last between 1 in-game hour and 18 in-game hours" -- one
tick is one in-world hour (`TICKS_PER_DAY = 24`)."""
WEATHER_FORECAST_LEAD_DAYS = 10
"""How far ahead `panem_bot.cogs.weather`'s poll generates each day's
forecast/predicted event -- Spec: meteorologists report a predicted
start time ahead of it actually happening. Also doubles as the
dashboard Weather tab's 10-day-ahead display window: since `ensure_
forecast` only ever generates the single day `today + this`, and is a
no-op once that day already has a row, running it every tick
(regardless of this constant's value) naturally keeps a rolling window
of exactly this many days' forecasts/event-decisions sitting ready at
all times -- bump this and both the lead time and the display horizon
move together. `/weather forecast`'s own "Tomorrow" field and the
dashboard's `weather_status.tomorrow` field are NOT this -- both use a
literal `+ 1` for "the actual next calendar day," independent of
however far the generation/display window itself reaches."""
WEATHER_START_DRIFT_TICKS = 3
"""An inclement event's *actual* start can land up to this many ticks
before or after its predicted start (Spec: "sometimes weather events
start before or after the predicted time"); `WEATHER_FIZZLE_CHANCE` is
separately how often it simply never starts at all."""
WEATHER_FIZZLE_CHANCE = 0.1

WEATHER_HEALTH_DAMAGE_PER_SEVERITY = 4.0
"""`Character.health` lost per tick a Simulation-mode character spends
outside (not inside an owned/leased/inn property) while an inclement
event is `ACTIVE` in their current district, multiplied by its severity.
Life/Story characters are exempt, matching the existing precedent that
only Simulation mode carries automatic stat damage (`panem_sim.systems.
needs`)."""
WEATHER_PROPERTY_DAMAGE_BASE_CHANCE = 0.5
"""Per-severity-point chance (so severity 6 is a near-certain roll) that
an unprepared `Property` in an affected district takes damage once an
event goes `ACTIVE`, reduced by `Property.weather_prep` for that specific
`WeatherKind` (`panem_shared.weather.property_damage_chance`)."""
WEATHER_PROPERTY_DAMAGE_RANGE = (5, 25)
"""`Property.damage_level` (0-100) gained on an unlucky roll, before the
prep-level reduction."""
WEATHER_PREP_MAX_LEVEL = 3
WEATHER_PREP_MATERIAL_GOOD_ID = "lumber"
WEATHER_PREP_COST_PER_LEVEL = 15
"""Flat `lumber` units + money spent raising one `WeatherKind`'s prep
level by one, up to `WEATHER_PREP_MAX_LEVEL` -- boarding up/reinforcing
reads the same regardless of which specific inclement kind is being
prepared for, a simplification noted in `panem_shared.weather`'s module
docstring."""
WEATHER_PREP_DAMAGE_REDUCTION_PER_LEVEL = 0.3
"""Multiplies `WEATHER_PROPERTY_DAMAGE_BASE_CHANCE` down by `(1 - level *
this)` for the `WeatherKind` being prepared against."""
WEATHER_REPAIR_COST_PER_POINT = 2
"""Money cost per point of `Property.damage_level` repaired."""

# ----------------------------------------------------- Reaction events

REACTION_EVENT_CHOICE_SECONDS = 20
"""How long a `ReactionEvent` pop-up's window stays live before it
auto-resolves as skipped (no archetype effect either way)."""
REACTION_EVENT_POLL_MINUTES = 20
"""Not a real poll cadence of its own -- purely the other half of
`REACTION_EVENT_TRIGGER_CHANCE`'s "once every ~X real minutes, on
average" framing, which `panem_shared.reactions._DASHBOARD_TRIGGER_
CHANCE` divides back out into a per-`/activity/dashboard/reactions/.../
status`-poll probability (see `REACTION_EVENT_DASHBOARD_POLL_SECONDS`).
Kept as a "minutes" constant rather than folding the ratio into
`REACTION_EVENT_TRIGGER_CHANCE` directly because it's the number a
designer actually wants to tune ("how often, roughly") without doing the
poll-interval division by hand."""
REACTION_EVENT_TRIGGER_CHANCE = 0.03
"""Spec: "occasionally" -- roughly once every `REACTION_EVENT_POLL_
MINUTES` real minutes, on average, for a character whose owner actively
has the Activity dashboard open (closing the dashboard stops the polling
that's the only thing still capable of rolling this -- there is no
background loop handing these out to someone who isn't there to see
one). Scaled down to a per-poll probability by `panem_shared.reactions.
_DASHBOARD_TRIGGER_CHANCE` rather than applied flat on every poll, which
polls far more often than once every `REACTION_EVENT_POLL_MINUTES`."""
REACTION_EVENT_DASHBOARD_POLL_SECONDS = 5
"""How often `app.js`'s own global poll calls `/activity/dashboard/
reactions/.../status` while the Activity is open -- purely the other
input `panem_shared.reactions._DASHBOARD_TRIGGER_CHANCE` needs to turn
`REACTION_EVENT_TRIGGER_CHANCE`/`REACTION_EVENT_POLL_MINUTES`'s "roughly
once every ~X minutes" into a per-poll probability; the frontend's own
poll interval must stay this value (or this constant must move to
wherever it actually changes) for that math to hold."""
ARCHETYPE_SCORE_MIN = -100.0
ARCHETYPE_SCORE_MAX = 100.0
ARCHETYPE_GOOD_DELTA = 8.0
ARCHETYPE_EVIL_DELTA = -8.0
ARCHETYPE_NEUTRAL_PULL = 0.35
"""A `ReactionChoice.NEUTRAL` pick multiplies the *current* score toward
0 by this fraction instead of adding a fixed delta -- Spec: "neutral will
also diminish people seeing you as good or evil, but by less than
choosing the opposite." Picking the opposite of an established streak
applies the full `ARCHETYPE_GOOD_DELTA`/`ARCHETYPE_EVIL_DELTA` (no
separate "reset", per Spec, just the ordinary delta -- consistency is
what the asymmetric neutral pull is for)."""
ARCHETYPE_GOOD_THRESHOLD = 25.0
ARCHETYPE_EVIL_THRESHOLD = -25.0
"""`panem_shared.reactions.archetype_label` reads "Good"/"Evil" past
these, "Neutral" in between."""

# ------------------------------------------------------------------ Rumors

RUMOR_BASE_RELIABILITY_RANGE = (10, 90)
RUMOR_INVESTIGATE_SHIFT_RANGE = (5, 20)
"""How much one `/rumor investigate` can move `Rumor.reliability_pct` up
or down -- the direction is decided by the investigation's own roll
(`panem_shared.rumors.investigate`), not fixed, and the magnitude is
random within this range so no two investigations of the same rumor feel
identical."""
RUMOR_MAX_INVESTIGATIONS = 5
"""Diminishing-returns cap -- past this many logged investigations, a
rumor's reliability is considered settled and further `/rumor
investigate` calls just report the existing findings."""
RUMOR_SPAWN_POLL_MINUTES = 60
RUMOR_SPAWN_CHANCE = 0.2
"""Flat per-district chance, each poll, of a fresh free-floating rumor
(`panem_bot.cogs.rumors`'s spawn loop) -- "sometimes" (Spec), not every
poll and not every district at once."""

# ----------------------------------------------------------------- Bulletin

BULLETIN_REMINDER_LEAD_MINUTES = 30
"""Default how-long-before DM reminder offered by a `BulletinEntry`'s
"Remind Me" button when the entry has a concrete `event_tick` -- players
can still ask for a different lead time via the command form."""
