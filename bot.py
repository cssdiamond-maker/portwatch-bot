"""PortWatch VI -> Discord bot (Race leaderboard).

Polls https://portwatch-vi.xyz/data/tracker.json and posts the "Race"
leaderboard to one Discord channel whenever the standings change
(new leader, rank moves, score changes, new entries, projects leaving).

The site works out each project's progress % in the browser, so this bot
recomputes it from the feed using the site's published scoring scale.
"""

import asyncio
import json
import logging
import os
import sys
import time
from datetime import datetime
from pathlib import Path

import aiohttp
import discord
from discord.ext import tasks
from dotenv import load_dotenv

load_dotenv()

TOKEN = os.environ["DISCORD_TOKEN"]
CHANNEL_ID = int(os.environ["CHANNEL_ID"])
POLL_MINUTES = int(os.getenv("POLL_MINUTES", "15"))
TOP_N = int(os.getenv("RACE_TOP_N", "10"))
UPDATE_MODE = os.getenv("RACE_UPDATE_MODE", "post").strip().lower()  # "post" or "edit"
STATE_FILE = Path(os.getenv("STATE_FILE", "state.json"))
# One-shot mode (used by GitHub Actions): check once, post if needed, exit.
RUN_ONCE = "--once" in sys.argv or os.getenv("RUN_ONCE", "").strip().lower() in {"1", "true", "yes"}

BASE_URL = "https://portwatch-vi.xyz"
DATA_URL = f"{BASE_URL}/data/tracker.json"

# The ladder, in order. Each step is worth 10 points (Exe runs = 10 ... Playable = 50).
STEPS = [
    ("loads", "Exe runs"),
    ("boots", "First frame"),
    ("menu", "Main menu"),
    ("world", "In the world"),
    ("playable", "Playable"),
]
MEDALS = {1: "🥇", 2: "🥈", 3: "🥉"}

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("portwatch-bot")


# ------------------------------------------------------------ scoring
def num(value):
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else 0.0


def unit(value):
    """Clamp a number to 0..1 (text such as "unknown" counts as 0)."""
    return max(0.0, min(1.0, num(value)))


def progress(effort):
    """Overall progress, 0-100, using the site's scale.

    Getting in is a ladder to 50 points (each step needs the one before it; a
    partial step counts proportionally). Once a build is Playable, four tracks
    fill the other 50 points: story 35%, rendering 25%, performance (fps/30) 20%,
    stability 20%.
    """
    gta = effort.get("gta") or {}

    ladder = 0.0
    for key, _ in STEPS:
        v = unit(gta.get(key))
        ladder += 10 * v
        if v < 1:
            break

    # Before the exe runs, "groundwork" fills the first 10 points.
    gw = effort.get("groundwork") or {}
    groundwork = sum(unit(gw.get(k)) for k in ("loader", "shaders", "graphics", "proven")) / 4
    total = max(ladder, 10 * groundwork)

    if unit(gta.get("playable")) >= 1:
        perf = unit(num(gta.get("fps")) / 30)
        tracks = (
            0.35 * unit(gta.get("story"))
            + 0.25 * unit(gta.get("render"))
            + 0.20 * perf
            + 0.20 * unit(gta.get("stability"))
        )
        total += 50 * tracks

    return round(total, 1)


def stage(effort):
    gta = effort.get("gta") or {}
    label = "Groundwork"
    for key, name in STEPS:
        if unit(gta.get(key)) >= 1:
            label = name
        else:
            break
    return label


def in_race(effort):
    """The race ranks tracked projects with public code that haven't been taken offline."""
    return effort.get("tier") == "tracked" and bool(effort.get("repo")) and not effort.get("nuked")


def build_race(data):
    rows = []
    for e in data.get("efforts", []):
        if not in_race(e):
            continue
        gta = e.get("gta") or {}
        rows.append(
            {
                "id": e["id"],
                "name": e.get("name", e["id"]),
                "repo": e.get("repo"),
                "score": progress(e),
                "stage": stage(e),
                "fps": num(gta.get("fps")) if unit(gta.get("playable")) >= 1 else 0.0,
                "stars": (e.get("stats") or {}).get("stars") or 0,
                "effort": e,
            }
        )
    rows.sort(key=lambda r: (-r["score"], -r["stars"]))
    for i, row in enumerate(rows, 1):
        row["rank"] = i
    return rows


# ------------------------------------------------------------ changes
def diff_race(old, rows):
    """Human-readable list of what moved since the last post."""
    new = {r["id"]: r for r in rows}
    changes = []

    old_leader = next((i for i, v in old.items() if v["rank"] == 1), None)
    if rows and old_leader and rows[0]["id"] != old_leader:
        changes.append(f"👑 New leader: **{rows[0]['name']}** ({rows[0]['score']}%)")

    for r in rows:
        prev = old.get(r["id"])
        if prev is None:
            if r["rank"] <= TOP_N:
                changes.append(f"🆕 **{r['name']}** entered the race at #{r['rank']} ({r['score']}%)")
            continue
        if r["rank"] == prev["rank"] and r["score"] == prev["score"]:
            continue
        if r["rank"] > TOP_N and prev["rank"] > TOP_N:
            continue
        arrow = "▲" if r["rank"] < prev["rank"] else "▼" if r["rank"] > prev["rank"] else "•"
        rank_txt = f"#{prev['rank']} → #{r['rank']}" if r["rank"] != prev["rank"] else f"#{r['rank']}"
        score_txt = f"{prev['score']}% → {r['score']}%" if r["score"] != prev["score"] else f"{r['score']}%"
        changes.append(f"{arrow} **{r['name']}** {rank_txt} · {score_txt}")

    for pid, prev in old.items():
        if pid not in new and prev["rank"] <= TOP_N:
            changes.append(f"❌ **{prev['name']}** left the race (was #{prev['rank']})")

    return changes


# ------------------------------------------------------------ embed
def clip(text, limit):
    text = str(text or "")
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def race_embed(data, rows, changes):
    lines = []
    for r in rows[:TOP_N]:
        badge = MEDALS.get(r["rank"], f"`{r['rank']}.`")
        name = f"[{r['name']}](https://github.com/{r['repo']})" if r.get("repo") else r["name"]
        line = f"{badge} {name} — **{r['score']}%** · {r['stage']}"
        if r["fps"]:
            line += f" · {r['fps']:g} fps"
        lines.append(line)

    embed = discord.Embed(
        title="GTA VI on PC: The Race",
        url=f"{BASE_URL}/#race",
        description=clip("\n".join(lines) or "No ranked projects right now.", 4096),
        color=0xFF3C8E,
    )
    if changes:
        shown = changes[:8]
        if len(changes) > 8:
            shown.append(f"…and {len(changes) - 8} more")
        embed.add_field(name="Changes since last update", value=clip("\n".join(shown), 1024), inline=False)

    exe = data.get("exe") or {}
    if exe.get("status"):
        embed.add_field(name="Executable", value=str(exe["status"]).capitalize(), inline=True)
    embed.add_field(name="Projects ranked", value=str(len(rows)), inline=True)

    embed.set_footer(text="PortWatch VI · projects with public code, scored on the site's scale")
    try:
        embed.timestamp = datetime.fromisoformat(data["updated"].replace("Z", "+00:00"))
    except (KeyError, ValueError, AttributeError):
        pass
    return embed


# ------------------------------------------------------------ leader detail card
VERIFICATION = {"portwatch": "Verified by PortWatch", "self-reported": "Self-reported"}


def bar(fraction, width=10):
    filled = round(unit(fraction) * width)
    return "▰" * filled + "▱" * (width - filled)


def to_epoch(iso):
    try:
        return int(datetime.fromisoformat(str(iso).replace("Z", "+00:00")).timestamp())
    except ValueError:
        return None


def vendor_of(effort):
    """GPU vendor tag (NVIDIA / AMD), from an explicit field if the feed has one."""
    for key in ("vendor", "gpuVendor", "gpu_vendor", "gpu"):
        value = effort.get(key)
        if isinstance(value, list):
            value = ", ".join(str(v) for v in value)
        if isinstance(value, str) and value.strip():
            value = value.strip()
            return value.upper() if value.lower() in {"nvidia", "amd", "intel"} else value
    # Fallback: only if the summary names exactly one vendor.
    text = (effort.get("summary") or "").lower()
    nvidia, amd = "nvidia" in text, ("amd" in text or "radeon" in text)
    if nvidia != amd:
        return "NVIDIA" if nvidia else "AMD"
    return None


def detail_embed(row, previous):
    """The detailed card for a project, like the expanded card on the site."""
    e = row["effort"]
    gta = e.get("gta") or {}
    repo = e.get("repo")
    repo_url = f"https://github.com/{repo}" if repo else f"{BASE_URL}/#race"

    intro = e.get("summary", "")
    if previous:
        if previous["gone"]:
            intro += f"\n\n**Takes #1** after **{previous['name']}** left the race."
        else:
            gap = round(row["score"] - previous["score"], 1)
            intro += f"\n\n**Takes #1 from {previous['name']}** ({previous['score']}%), ahead by **{gap}** points."

    embed = discord.Embed(
        title=clip(f"👑 New #1: {row['name']}", 256),
        url=repo_url,
        description=clip(intro, 4096),
        color=0xF1C40F,
    )
    if e.get("avatar"):
        embed.set_thumbnail(url=f"{BASE_URL}/{e['avatar'].lstrip('/')}")

    embed.add_field(
        name="Progress",
        value=f"`{bar(row['score'] / 100, 20)}` **{row['score']}%** · {row['stage']}",
        inline=False,
    )

    tags = [e.get("approach"), e.get("target"), vendor_of(e)]
    verification = e.get("verification")
    if verification:
        tags.append(VERIFICATION.get(verification, str(verification).capitalize()))
    tags = [t for t in tags if t]
    if tags:
        embed.add_field(name="Details", value=clip(" · ".join(tags), 1024), inline=False)

    marks = []
    for key, label in STEPS:
        v = unit(gta.get(key))
        marks.append(f"{'✅' if v >= 1 else '◐' if v > 0 else '▫️'} {label}")
    embed.add_field(name="Milestones", value=clip("  ".join(marks), 1024), inline=False)

    if unit(gta.get("playable")) >= 1:
        stability = gta.get("stability")
        stability_txt = f"{bar(stability)} {unit(stability) * 100:.0f}%" if isinstance(stability, (int, float)) else "unknown"
        fps = num(gta.get("fps"))
        embed.add_field(
            name="How well it plays",
            value=clip(
                f"**Story progress** {bar(gta.get('story'))} {unit(gta.get('story')) * 100:.0f}%\n"
                f"**Rendering** {bar(gta.get('render'))} {unit(gta.get('render')):.2f}\n"
                f"**Performance** {bar(fps / 30)} {fps:g} FPS\n"
                f"**Stability** {stability_txt}",
                1024,
            ),
            inline=False,
        )

    highlights = [clip(h, 180) for h in (e.get("highlights") or [])[:5]]
    if highlights:
        embed.add_field(name="What works", value=clip("\n".join("✅ " + h for h in highlights), 1024), inline=False)
    blockers = [clip(b, 180) for b in (e.get("blockers") or [])[:5]]
    if blockers:
        embed.add_field(name="What's blocking", value=clip("\n".join("➖ " + b for b in blockers), 1024), inline=False)

    stats = e.get("stats") or {}
    parts = []
    if stats.get("stars") is not None:
        parts.append(f"⭐ {stats['stars']:,}")
    if stats.get("forks") is not None:
        parts.append(f"🍴 {stats['forks']:,}")
    if stats.get("openIssues") is not None:
        parts.append(f"❗ {stats['openIssues']:,} open")
    if stats.get("commits7d"):
        c = stats["commits7d"]
        parts.append(f"{c}{'+' if c >= 100 else ''} commits / 7d")
    pushed = to_epoch(stats["pushedAt"]) if stats.get("pushedAt") else None
    if pushed:
        parts.append(f"pushed <t:{pushed}:R>")
    if parts:
        embed.add_field(name="Repository", value=clip(" · ".join(parts), 1024), inline=False)

    links = []
    if repo:
        links.append(f"[GitHub]({repo_url})")
    proof = e.get("proof") or {}
    if proof.get("url"):
        links.append(f"[{clip(proof.get('label') or 'Watch video', 60)} ↗]({proof['url']})")
    links.append(f"[PortWatch race]({BASE_URL}/#race)")
    embed.add_field(name="Links", value=" · ".join(links), inline=False)

    if e.get("assessedAt"):
        embed.set_footer(text=f"Reviewed {e['assessedAt']} · PortWatch VI")
    else:
        embed.set_footer(text="PortWatch VI")
    return embed


# ------------------------------------------------------------ state
def load_state():
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            log.warning("state file is corrupt, starting fresh")
    return {}


def save_state(state):
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(STATE_FILE)


# ------------------------------------------------------------ bot
class RaceBot(discord.Client):
    def __init__(self):
        super().__init__(intents=discord.Intents.none())
        self.session = None
        self.channel = None

    async def setup_hook(self):
        self.session = aiohttp.ClientSession(
            headers={"User-Agent": "portwatch-discord-bot/2.0"},
            timeout=aiohttp.ClientTimeout(total=30),
        )
        if not RUN_ONCE:
            self.poll.start()

    async def close(self):
        if self.session:
            await self.session.close()
        await super().close()

    async def on_ready(self):
        log.info("Logged in as %s", self.user)

    async def fetch_data(self):
        # Cache-busting query string + no-cache headers so we never get an old copy.
        params = {"_": str(int(time.time()))}
        headers = {"Cache-Control": "no-cache", "Pragma": "no-cache"}
        async with self.session.get(DATA_URL, params=params, headers=headers) as resp:
            resp.raise_for_status()
            data = await resp.json(content_type=None)
        log.info("Fetched feed, updated=%s, projects=%d", data.get("updated"), len(data.get("efforts", [])))
        return data

    async def publish(self, state, embed):
        if UPDATE_MODE == "edit" and state.get("message_id"):
            try:
                message = await self.channel.fetch_message(state["message_id"])
                await message.edit(embed=embed)
                return
            except discord.NotFound:
                pass  # the old message was deleted: post a new one
        message = await self.channel.send(embed=embed)
        state["message_id"] = message.id

    async def check(self):
        """One check of the site; posts to Discord if the race changed."""
        try:
            data = await self.fetch_data()
        except Exception as exc:
            log.warning("fetch failed: %s", exc)
            return

        state = load_state()
        if data.get("updated") and data["updated"] == state.get("updated"):
            return  # the site hasn't refreshed its data since the last check

        rows = build_race(data)
        old = state.get("race")  # None on the very first run
        changes = diff_race(old, rows) if old is not None else []

        if old is None or changes:
            old_leader = next((i for i, v in (old or {}).items() if v["rank"] == 1), None)
            leader_changed = bool(rows) and (old is None or rows[0]["id"] != old_leader)
            try:
                await self.publish(state, race_embed(data, rows, changes))
                log.info("Posted the race (%d projects, %d changes)", len(rows), len(changes))
                if leader_changed:
                    previous = None
                    if old and old_leader:
                        still = next((r for r in rows if r["id"] == old_leader), None)
                        previous = {
                            "name": old[old_leader]["name"],
                            "score": still["score"] if still else old[old_leader]["score"],
                            "gone": still is None,
                        }
                    await self.channel.send(embed=detail_embed(rows[0], previous))
                    log.info("Posted the detail card for the new leader: %s", rows[0]["name"])
            except discord.DiscordException as exc:
                log.error("Discord error, will retry next cycle: %s", exc)
                return
        else:
            log.info("The race hasn't changed")

        state["race"] = {r["id"]: {"name": r["name"], "rank": r["rank"], "score": r["score"]} for r in rows}
        state["updated"] = data.get("updated")
        save_state(state)

    @tasks.loop(minutes=POLL_MINUTES)
    async def poll(self):
        await self.check()

    @poll.before_loop
    async def before_poll(self):
        await self.wait_until_ready()
        self.channel = self.get_channel(CHANNEL_ID) or await self.fetch_channel(CHANNEL_ID)
        log.info("Posting to #%s every time the race changes (checking every %d min)",
                 getattr(self.channel, "name", CHANNEL_ID), POLL_MINUTES)


async def run_once():
    bot = RaceBot()
    async with bot:
        await bot.login(TOKEN)  # no always-on connection needed, just the HTTP API
        bot.channel = await bot.fetch_channel(CHANNEL_ID)
        await bot.check()


if __name__ == "__main__":
    if RUN_ONCE:
        asyncio.run(run_once())
    else:
        RaceBot().run(TOKEN)
