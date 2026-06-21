import os
import json
import csv
import io
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import requests
import discord
from discord.ext import commands, tasks
from dotenv import load_dotenv


load_dotenv()

DISCORD_TOKEN = os.getenv("DISCORD_TOKEN")
GUILD_ID = int(os.getenv("GUILD_ID"))
SHEET_CSV_URL = os.getenv("SHEET_CSV_URL")
FARM_REPORT_CHANNEL_NAME = (os.getenv("FARM_REPORT_CHANNEL_NAME") or "farms").strip().lower().replace("#", "")

TZ = ZoneInfo("Europe/Berlin")
DATA_FILE = "clock_data.json"


def load_clock_data():
    if not os.path.exists(DATA_FILE):
        return {
            "reminded": {},
            "clocked_in_channels": {},
            "announcement_batches": []
        }

    with open(DATA_FILE, "r") as f:
        data = json.load(f)

    if "reminded" not in data:
        data["reminded"] = {}

    if "clocked_in_channels" not in data:
        data["clocked_in_channels"] = {}

    if "announcement_batches" not in data:
        data["announcement_batches"] = []

    return data


def save_clock_data():
    with open(DATA_FILE, "w") as f:
        json.dump(clock_data, f, indent=4)


def load_schedule_from_csv():
    response = requests.get(SHEET_CSV_URL)
    response.raise_for_status()

    csv_text = response.text
    reader = csv.DictReader(io.StringIO(csv_text))

    schedule = []

    for row in reader:
        if not row.get("account"):
            continue

        announcement_channel = ""

        if "announcement_channel_name" in row and row["announcement_channel_name"]:
            announcement_channel = row["announcement_channel_name"].strip().lower()

        schedule.append({
            "account": row["account"].strip(),
            "channel_name": row["channel_name"].strip().lower(),
            "shift_time": row["shift_time"].strip(),
            "scheduled_chatter_username": row["scheduled_chatter_username"].strip().lower().replace("@", ""),
            "supervisor_role_name": row["supervisor_role_name"].strip().replace("@", ""),
            "announcement_channel_name": announcement_channel
        })

    return schedule


clock_data = load_clock_data()
schedule_cache = []

intents = discord.Intents.default()
intents.members = True
intents.message_content = True

bot = commands.Bot(command_prefix="!", intents=intents)


@bot.event
async def on_message(message):
    if message.author == bot.user:
        return

    print(f"SAW MESSAGE: {message.author} said {message.content}")
    await bot.process_commands(message)


def find_member_by_username(guild, username):
    username = username.lower().replace("@", "").strip()

    for member in guild.members:
        possible_names = [
            member.name.lower(),
            member.display_name.lower()
        ]

        if member.global_name:
            possible_names.append(member.global_name.lower())

        if username in possible_names:
            return member

    return None


def find_channel_by_name(guild, channel_name):
    channel_name = channel_name.lower().replace("#", "").strip()

    for channel in guild.text_channels:
        if channel.name.lower() == channel_name:
            return channel

    return None


def find_role_by_name(guild, role_name):
    role_name = role_name.lower().replace("@", "").strip()

    for role in guild.roles:
        if role.name.lower() == role_name:
            return role

    return None


def get_unique_announcement_channels():
    channels = []

    for shift in schedule_cache:
        channel_name = shift.get("announcement_channel_name", "").strip().lower()

        if channel_name and channel_name not in channels:
            channels.append(channel_name)

    return channels


def find_account_by_source_channel(channel_name):
    channel_name = channel_name.lower().replace("#", "").strip()

    for shift in schedule_cache:
        possible_channels = [
            shift.get("channel_name", "").lower(),
            shift.get("announcement_channel_name", "").lower()
        ]

        if channel_name in possible_channels:
            return shift.get("account", "Unknown Model")

    return "Unknown Model"


def create_announcement_batch_id():
    return datetime.now(TZ).strftime("%Y%m%d-%H%M%S")


def get_latest_active_announcement_batch():
    batches = clock_data.get("announcement_batches", [])

    for batch in reversed(batches):
        if not batch.get("deleted", False):
            return batch

    return None


@bot.event
async def on_ready():
    global schedule_cache

    schedule_cache = load_schedule_from_csv()

    if not shift_reminder_loop.is_running():
        shift_reminder_loop.start()

    print(f"Logged in as {bot.user}")
    print(f"Loaded {len(schedule_cache)} shifts.")


@bot.command()
async def clockin(ctx):
    username = ctx.author.name.lower()
    channel_name = ctx.channel.name.lower()
    now = datetime.now(TZ).strftime("%Y-%m-%d %H:%M:%S")

    if channel_name in clock_data["clocked_in_channels"]:
        await ctx.send("Someone is already clocked in for this account.")
        return

    clock_data["clocked_in_channels"][channel_name] = {
        "username": username,
        "time": now
    }

    save_clock_data()

    await ctx.send(
        f"✅ {ctx.author.mention} clocked in for **{channel_name}** at **{now}**"
    )


@bot.command()
async def clockout(ctx):
    channel_name = ctx.channel.name.lower()
    now = datetime.now(TZ)

    if channel_name not in clock_data["clocked_in_channels"]:
        await ctx.send("Nobody is currently clocked in for this account.")
        return

    clockin_data = clock_data["clocked_in_channels"][channel_name]

    start = datetime.strptime(
        clockin_data["time"],
        "%Y-%m-%d %H:%M:%S"
    ).replace(tzinfo=TZ)

    duration = now - start
    user_who_clocked_in = clockin_data["username"]

    del clock_data["clocked_in_channels"][channel_name]
    save_clock_data()

    total_minutes = int(duration.total_seconds() // 60)
    hours = total_minutes // 60
    minutes = total_minutes % 60

    await ctx.send(
        f"🔴 **{user_who_clocked_in}** clocked out from **{channel_name}**.\n"
        f"Shift duration: **{hours}h {minutes}m**"
    )


@bot.command()
async def status(ctx):
    if not clock_data["clocked_in_channels"]:
        await ctx.send("Nobody is currently clocked in on any account.")
        return

    msg = "**Currently clocked in by account/channel:**\n"

    for channel_name, info in clock_data["clocked_in_channels"].items():
        msg += f"**{channel_name}** — {info['username']} since **{info['time']}**\n"

    await ctx.send(msg)


@bot.command()
async def reloadschedule(ctx):
    global schedule_cache

    schedule_cache = load_schedule_from_csv()
    clock_data["reminded"] = {}
    save_clock_data()

    await ctx.send(
        f"✅ Schedule reloaded and reminders reset. Shifts loaded: **{len(schedule_cache)}**"
    )


@bot.command()
async def announcement(ctx, *, message: str = None):
    if not message:
        await ctx.send("Please write the announcement after the command.")
        return

    guild = bot.get_guild(GUILD_ID)

    if guild is None:
        await ctx.send("❌ Guild not found. Check GUILD_ID.")
        return

    announcement_channels = get_unique_announcement_channels()

    if not announcement_channels:
        await ctx.send(
            "❌ No announcement channels found in the sheet. "
            "Add `announcement_channel_name` column first."
        )
        return

    batch_id = create_announcement_batch_id()

    announcement_text = f"📢 **ANNOUNCEMENT**\n\n{message}"

    if len(announcement_text) > 2000:
        await ctx.send("❌ Announcement is too long. Discord limit is 2000 characters.")
        return

    sent_channels = []
    failed_channels = []
    sent_messages = []

    for channel_name in announcement_channels:
        channel = find_channel_by_name(guild, channel_name)

        if channel is None:
            failed_channels.append(channel_name)
            continue

        try:
            sent_message = await channel.send(announcement_text)

            sent_channels.append(channel_name)

            sent_messages.append({
                "channel_name": channel_name,
                "channel_id": sent_message.channel.id,
                "message_id": sent_message.id
            })

        except Exception as e:
            print(f"Failed to send announcement to {channel_name}: {e}")
            failed_channels.append(channel_name)

    if sent_messages:
        batch = {
            "batch_id": batch_id,
            "created_at": datetime.now(TZ).strftime("%Y-%m-%d %H:%M:%S"),
            "created_by": ctx.author.name,
            "text_preview": message[:150],
            "messages": sent_messages,
            "deleted": False
        }

        clock_data["announcement_batches"].append(batch)
        clock_data["announcement_batches"] = clock_data["announcement_batches"][-50:]

        save_clock_data()

    reply = ""

    if sent_channels:
        reply += f"✅ Announcement sent to **{len(sent_channels)}** channels.\n\n"
        reply += f"**Batch ID:** `{batch_id}`\n\n"
        reply += "To delete this announcement:\n"
        reply += f"`!deleteannouncement {batch_id}`\n"
        reply += "or\n"
        reply += "`!deleteannouncement latest`\n\n"
        reply += "**Sent to:**\n"
        reply += "\n".join([f"- #{name}" for name in sent_channels])

    if failed_channels:
        if reply:
            reply += "\n\n"

        reply += "❌ Failed / not found:\n"
        reply += "\n".join([f"- #{name}" for name in failed_channels])

    if not reply:
        reply = "❌ Announcement was not sent to any channel."

    await ctx.send(reply)


@bot.command()
async def announcements(ctx):
    batches = clock_data.get("announcement_batches", [])

    active_batches = [
        batch for batch in batches
        if not batch.get("deleted", False)
    ]

    if not active_batches:
        await ctx.send("No active announcements found.")
        return

    last_batches = active_batches[-10:]
    last_batches.reverse()

    msg = "**Recent active announcements:**\n\n"

    for batch in last_batches:
        batch_id = batch.get("batch_id", "unknown")
        created_at = batch.get("created_at", "unknown time")
        created_by = batch.get("created_by", "unknown")
        text_preview = batch.get("text_preview", "")
        channel_count = len(batch.get("messages", []))

        msg += f"**{batch_id}**\n"
        msg += f"Created: `{created_at}` by **{created_by}**\n"
        msg += f"Channels: **{channel_count}**\n"
        msg += f"Preview: {text_preview}\n"
        msg += f"Delete: `!deleteannouncement {batch_id}`\n\n"

    await ctx.send(msg)


@bot.command()
async def deleteannouncement(ctx, batch_id: str = None):
    if not batch_id:
        await ctx.send(
            "Please write which announcement to delete.\n\n"
            "Examples:\n"
            "`!deleteannouncement latest`\n"
            "`!deleteannouncement 20260620-123456`"
        )
        return

    guild = bot.get_guild(GUILD_ID)

    if guild is None:
        await ctx.send("❌ Guild not found. Check GUILD_ID.")
        return

    batch = None

    if batch_id.lower() == "latest":
        batch = get_latest_active_announcement_batch()
    else:
        for saved_batch in clock_data.get("announcement_batches", []):
            if saved_batch.get("batch_id") == batch_id:
                batch = saved_batch
                break

    if batch is None:
        await ctx.send("❌ Announcement batch not found.")
        return

    if batch.get("deleted", False):
        await ctx.send("This announcement batch was already marked as deleted.")
        return

    deleted_count = 0
    already_deleted_count = 0
    failed_messages = []

    for message_info in batch.get("messages", []):
        channel_id = message_info.get("channel_id")
        message_id = message_info.get("message_id")
        channel_name = message_info.get("channel_name", "unknown-channel")

        channel = bot.get_channel(int(channel_id)) if channel_id else None

        if channel is None:
            channel = find_channel_by_name(guild, channel_name)

        if channel is None:
            failed_messages.append(f"#{channel_name} — channel not found")
            continue

        try:
            discord_message = await channel.fetch_message(int(message_id))
            await discord_message.delete()
            deleted_count += 1

        except discord.NotFound:
            already_deleted_count += 1

        except discord.Forbidden:
            failed_messages.append(f"#{channel_name} — no permission to delete")

        except Exception as e:
            print(f"Failed to delete announcement from {channel_name}: {e}")
            failed_messages.append(f"#{channel_name} — delete failed")

    batch["deleted"] = True
    batch["deleted_at"] = datetime.now(TZ).strftime("%Y-%m-%d %H:%M:%S")
    batch["deleted_by"] = ctx.author.name
    save_clock_data()

    reply = ""

    reply += f"🗑️ Delete finished for batch `{batch.get('batch_id')}`.\n\n"
    reply += f"Deleted: **{deleted_count}** messages\n"
    reply += f"Already deleted / not found: **{already_deleted_count}** messages\n"

    if failed_messages:
        reply += "\n❌ Failed:\n"
        reply += "\n".join(failed_messages)

    await ctx.send(reply)


@bot.command()
async def announcementchannels(ctx):
    channels = get_unique_announcement_channels()

    if not channels:
        await ctx.send("No announcement channels found in the sheet.")
        return

    msg = "**Announcement channels from sheet:**\n"
    msg += "\n".join([f"- #{channel}" for channel in channels])

    await ctx.send(msg)


@bot.command()
async def farm(ctx, fan_id: str = None, amount: str = None):
    if not fan_id or not amount:
        await ctx.send("Use it like this: `!farm u32475632407 3K`")
        return

    guild = bot.get_guild(GUILD_ID)

    if guild is None:
        await ctx.send("❌ Guild not found. Check GUILD_ID.")
        return

    if not FARM_REPORT_CHANNEL_NAME:
        await ctx.send("❌ FARM_REPORT_CHANNEL_NAME is not set in `.env`.")
        return

    report_channel = find_channel_by_name(guild, FARM_REPORT_CHANNEL_NAME)

    if report_channel is None:
        await ctx.send(f"❌ Farm report channel not found: `{FARM_REPORT_CHANNEL_NAME}`")
        return

    model_name = find_account_by_source_channel(ctx.channel.name)
    chatter_name = ctx.author.display_name

    farm_embed = discord.Embed(
        title=f"🌽 {amount.upper()} FARM LOGGED",
        description=(
            f"👤 **{model_name}**   |   "
            f"💬 **{chatter_name}**   |   "
            f"🆔 `{fan_id}`"
        ),
        color=discord.Color.gold(),
        timestamp=datetime.now(TZ)
    )

    farm_embed.set_footer(text=f"Logged from #{ctx.channel.name}")

    await report_channel.send(embed=farm_embed)

    await ctx.send(
        f"✅ Farm logged for **{model_name}** and sent to #{FARM_REPORT_CHANNEL_NAME}."
    )


@bot.command()
async def checkreminders(ctx):
    now = datetime.now(TZ)
    today = now.strftime("%Y-%m-%d")

    guild = bot.get_guild(GUILD_ID)

    if guild is None:
        await ctx.send("❌ Guild not found. GUILD_ID is wrong.")
        return

    checked = 0
    possible = 0

    for shift in schedule_cache:
        checked += 1

        try:
            shift_datetime = datetime.strptime(
                f"{today} {shift['shift_time']}",
                "%Y-%m-%d %H:%M"
            ).replace(tzinfo=TZ)
        except ValueError:
            await ctx.send(
                f"❌ Invalid shift time: `{shift['shift_time']}` for `{shift['account']}`"
            )
            continue

        reminder_time = shift_datetime - timedelta(minutes=10)

        scheduled_username = shift["scheduled_chatter_username"]
        channel_name = shift["channel_name"]

        reminder_key = f"{today}-{shift['account']}-{channel_name}-{shift['shift_time']}"

        someone_clocked_in_for_this_channel = (
            channel_name in clock_data["clocked_in_channels"]
        )

        should_warn = (
            reminder_time <= now < shift_datetime
            and not someone_clocked_in_for_this_channel
            and reminder_key not in clock_data["reminded"]
        )

        print(
            f"MANUAL CHECK | account={shift['account']} | channel={channel_name} | "
            f"shift={shift_datetime.strftime('%H:%M')} | now={now.strftime('%H:%M')} | "
            f"reminder={reminder_time.strftime('%H:%M')} | "
            f"clocked_in={someone_clocked_in_for_this_channel} | "
            f"already_reminded={reminder_key in clock_data['reminded']} | "
            f"should_warn={should_warn}"
        )

        if should_warn:
            possible += 1

            channel = find_channel_by_name(guild, channel_name)
            member = find_member_by_username(guild, scheduled_username)
            supervisor_role = find_role_by_name(guild, shift["supervisor_role_name"])

            if channel is None:
                await ctx.send(f"❌ Channel not found: `{channel_name}`")
                continue

            if member is None:
                await ctx.send(f"❌ Member not found: `{scheduled_username}`")
                continue

            if supervisor_role is None:
                await ctx.send(
                    f"❌ Supervisor role not found: `{shift['supervisor_role_name']}`"
                )
                continue

            await channel.send(
                f"⏰ {member.mention} your shift starts in **10 minutes** "
                f"and nobody is clocked in for this account yet.\n\n"
                f"**Account:** {shift['account']}\n"
                f"{supervisor_role.mention} please check this."
            )

            clock_data["reminded"][reminder_key] = True
            save_clock_data()

            await ctx.send(
                f"✅ Sent reminder for `{shift['account']}` in `#{channel_name}`"
            )

    if possible == 0:
        await ctx.send(
            f"Checked **{checked} shifts**. No reminders are due right now.\n"
            f"Current bot time: **{now.strftime('%H:%M')}**"
        )


@tasks.loop(minutes=1)
async def shift_reminder_loop():
    now = datetime.now(TZ)
    today = now.strftime("%Y-%m-%d")

    guild = bot.get_guild(GUILD_ID)

    if guild is None:
        print("Guild not found.")
        return

    for shift in schedule_cache:
        try:
            shift_datetime = datetime.strptime(
                f"{today} {shift['shift_time']}",
                "%Y-%m-%d %H:%M"
            ).replace(tzinfo=TZ)
        except ValueError:
            print(f"Invalid shift time: {shift['shift_time']} for {shift['account']}")
            continue

        reminder_time = shift_datetime - timedelta(minutes=10)

        scheduled_username = shift["scheduled_chatter_username"]
        channel_name = shift["channel_name"]

        reminder_key = f"{today}-{shift['account']}-{channel_name}-{shift['shift_time']}"

        someone_clocked_in_for_this_channel = (
            channel_name in clock_data["clocked_in_channels"]
        )

        should_warn = (
            reminder_time <= now < shift_datetime
            and not someone_clocked_in_for_this_channel
            and reminder_key not in clock_data["reminded"]
        )

        print(
            f"CHECK | account={shift['account']} | channel={channel_name} | "
            f"shift={shift_datetime.strftime('%H:%M')} | now={now.strftime('%H:%M')} | "
            f"reminder={reminder_time.strftime('%H:%M')} | "
            f"clocked_in={someone_clocked_in_for_this_channel} | "
            f"already_reminded={reminder_key in clock_data['reminded']} | "
            f"should_warn={should_warn}"
        )

        if should_warn:
            print(
                f"SENDING REMINDER: {shift['account']} | "
                f"{channel_name} | {scheduled_username}"
            )

            channel = find_channel_by_name(guild, channel_name)
            member = find_member_by_username(guild, scheduled_username)
            supervisor_role = find_role_by_name(
                guild,
                shift["supervisor_role_name"]
            )

            if channel is None:
                print(f"Channel not found: {channel_name}")
                continue

            if member is None:
                print(f"Member not found: {scheduled_username}")
                continue

            if supervisor_role is None:
                print(f"Supervisor role not found: {shift['supervisor_role_name']}")
                continue

            await channel.send(
                f"⏰ {member.mention} your shift starts in **10 minutes** "
                f"and nobody is clocked in for this account yet.\n\n"
                f"**Account:** {shift['account']}\n"
                f"{supervisor_role.mention} please check this."
            )

            clock_data["reminded"][reminder_key] = True
            save_clock_data()


bot.run(DISCORD_TOKEN)