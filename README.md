# WordCounter

<p align="center">
  <a href="https://discord.com/oauth2/authorize?client_id=1551875701748277299&permissions=277295131712&scope=bot+applications.commands&integration_type=0">
    <img src="https://img.shields.io/badge/Invite%20Bot-Discord%20App-B85A24?style=for-the-badge&logo=discord&logoColor=white" alt="Invite Bot" />
  </a>
  &nbsp;
  <a href="https://discord.gg/prUsgFHvRS">
    <img src="https://img.shields.io/badge/Support%20Server-Join%20Community-1D335B?style=for-the-badge&logo=discord&logoColor=white" alt="Support Server" />
  </a>
  &nbsp;
  <a href="https://wordcounter.dev">
    <img src="https://img.shields.io/badge/Website-wordcounter.dev-1D335B?style=for-the-badge" alt="Website" />
  </a>
  &nbsp;
  <a href="https://github.com/Megildur/WordCounter/releases/tag/v6.0.1">
    <img src="https://img.shields.io/badge/Release-v6.0.1-8C96AC?style=for-the-badge" alt="Release v6.0.1" />
  </a>
</p>

A Discord bot that counts **words**, **messages**, **attachments** (including stickers and links), **emojis** (Unicode and custom) and **custom keywords** in your server, and, where a server turns it on, the **time members spend in voice channels**. It keeps monthly history per channel and can count messages sent before it joined.

## Links

| | |
| :--- | :--- |
| Invite WordCounter | [Add the bot to a server](https://discord.com/oauth2/authorize?client_id=1551875701748277299&permissions=277295131712&scope=bot+applications.commands&integration_type=0) |
| Website and dashboard | [wordcounter.dev](https://wordcounter.dev) |
| Support server | [discord.gg/prUsgFHvRS](https://discord.gg/prUsgFHvRS) |
| Support email | [support@wordcounter.dev](mailto:support@wordcounter.dev) |
| Source and releases | [Megildur/WordCounter](https://github.com/Megildur/WordCounter) |
| Privacy Policy | [wordcounter.dev/privacy](https://wordcounter.dev/privacy) |
| Terms of Service | [wordcounter.dev/terms](https://wordcounter.dev/terms) |

## What it does

- **Live tracking.** Every message in a tracked channel is counted as it's sent, and counts are corrected when a message that was counted is edited or deleted. A forwarded message is one message, without the words and files in it, and what Discord posts itself (joins, pins, boosts, a poll's results) isn't counted. A message from before tracking, from a gap while it was off, from before its channel was added, or from before a reset changes the counts only if `/analyze_chat` counted it, because its counts were never in the totals (after a reset, only if the analysis ran after it).
- **Monthly history.** Everything is grouped by month and channel, both for live tracking and for past messages.
- **Voice time.** Off until a server turns it on in `/settings` > Voice Time (or the dashboard). WordCounter counts how long members spend in the server's voice and stage channels, in seconds, per channel, month and day; it never joins a call and keeps no audio, only the time. The AFK channel, bots, and the channels, roles and members the server doesn't count are left out. Muted members, a stage's audience among them, count unless the server says not to; deafened members and someone alone in a channel (a bot is no company) count only if the server says so. Time is saved when someone leaves, moves or stops counting, and every 5 minutes while they stay, and time while WordCounter is offline isn't counted. Voice time shows in `/stats user`, `/count`, `/leaderboard` (Voice time, and Overall: a point per message plus a point per whole minute in voice) and on the website. A reset of counts deletes it, and Allow re-analysis keeps it, since messages can't rebuild it.
- **Member stats** (`/stats user`). Totals at the top, then a month-by-month view you can page through, with a per-channel breakdown. Channels that you can't see, or that not everyone in the server can see when the reply is public, are added together without their names, and a keyword that was said only there isn't named in the totals either.
- **Count lookups** (`/count`). One command for any number: words, messages, attachments, emojis, voice time or a keyword, in a channel, a category or the whole server, for one member or everyone, today, the last 7 or 30 days, this or last month, this year, all time or your own dates, as a total or the top members or channels. Buttons switch the place and menus the time frame and ranking. A category counts the channels in it that whoever reads the answer can see (everyone in the server for a public one), a ranking of channels adds the others up in one line, and a channel you can't see isn't looked up. An answer about a channel that not everyone in the server can see, here or from `/leaderboard`, is private unless it is asked for where the same people read it. Global numbers (every server's, but those whose staff turned sharing off in `/settings`) only show when asked for, and any but words and messages only once five servers have counted it, rounded until 20 have.
- **Leaderboards** (`/leaderboard [channel] [metric] [timeframe]`). Switch between words, messages, attachments, emojis, voice time, overall, keywords and swears. Pick a channel (with its monthly history) or a category (the channels in it that whoever reads the answer can see), and a time frame. A thread counts under its channel, so picking one ranks the whole channel. Your own line is marked, here and in `/count`'s top members, and a page you aren't on says your place. An empty board says so when the server doesn't count what it ranks. A board ranks the first 1,000 members, and overall adds up everyone's messages and voice time before it ranks them.
- **Past messages** (`/analyze_chat`). Counts messages that weren't counted live:
  - WordCounter records when tracking is turned on and off, and which channels were counted when, so messages already counted live are skipped and nothing is counted twice. Gaps when tracking was off are filled in, messages wiped by a reset are counted again, and a channel that was added to the tracked list later, or taken off the ignore list, is counted up to that moment. A member who was analyzed before such a channel was added needs **Allow re-analysis** to have its older messages counted. Channels that were added before WordCounter kept this record are taken as counted all along.
  - `single_user` uses Discord's message search to find one member's messages, usually in a few minutes. If search isn't available for the server or Discord keeps failing to answer, it reads channel history instead. A thread that was deleted or is closed to the bot isn't counted, because the server's thread, forum and ignore settings can't be checked for it, and is listed at the end.
  - `whole_server` reads every tracked channel, voice chat and thread (active and archived) once, 100 messages per request, and credits each message to its author. Threads, forum posts or voice chats that the server doesn't count are neither read nor listed. Channels the bot can't read, and ones Discord kept failing on (reading them or listing their threads) for 15 minutes, are listed at the end so you know what was left out. Private channels the bot can't view are only counted there, unless you put the channel itself on the tracked list or in the swear jar's channel rules.
  - Channel reads save a checkpoint every minute. If the bot restarts mid-run, it picks up where it stopped on its own, and if what the server counts was changed in between, the result says that its two parts were counted by different settings. A checkpoint or the final save that can't reach the database keeps its counts and tries again (the next checkpoint, or after a wait growing to a minute), so a database outage doesn't stop the run or lose what it read. After three checkpoints in a row that couldn't be saved, it stops reading until one is. A run that can't reach the database while it starts or resumes is paused, says so on its card, and goes on by itself once the database answers.
  - A run never finishes on a server it can't read. While the server is in a Discord outage, or after WordCounter was removed from it, the run waits at its last checkpoint and goes on by itself once the server is back. With tracking (or the swear jar, for past swears) turned off it waits until that is on again and somebody runs the command. An interrupted past swears run whose jar is off is ended when somebody starts another analysis: what it counted stays, and a later run reads only the rest.
  - The search of `single_user` saves nothing until it ends, so a restart ends it, and its card says to run it again.
  - Rules that go by roles (ignored roles, and keywords for some roles only) use the roles a member has when the analysis runs. Discord doesn't say which roles someone had who left the server, so their messages are counted as those of a member without any.
  - If a member's stored data is deleted (`/owner delete_data`) while their messages are being counted, nothing more is counted for them, and the result says so instead of calling them analyzed. That holds after a restart too: a past swears run notes the member's ID, so it still leaves them out when it goes on, and the note is deleted with the run when it ends.
  - Each member is analyzed once. Members the server ignores, by name or by role, aren't analyzed and aren't marked as analyzed either. To redo it, **Allow re-analysis** in `/settings` clears that member's counts first, so the next run rebuilds their full history without counting anything twice.
  - Messages from the last 120 days also go into the day-by-day counts (Today and the last 7 or 30 days), by the server's time zone. Months are counted by UTC, and an answer for one says so while it is another month in the server.
- **Website** ([wordcounter.dev](https://wordcounter.dev)). Log in with Discord to see your own stats in every server you share with WordCounter. In servers where you have Manage Server, you also get the leaderboards, every member's stats, the server's analytics, a count lookup that works like `/count`, every setting of `/settings` and the swear jar's settings, in a menu down the side (a drawer on phones): tracking and channels, what's counted, keywords with a rule builder for each one, who and where, voice time, replies and display, quick setups that list exactly what they would change, the swear jar, the server banner with a preview, and data and resets. Settings save without reloading the page: a bar at the bottom appears as soon as something is changed, with Save and Discard, a problem is shown next to the setting it's about, and leaving with unsaved changes asks first. Every form also works in a browser with scripts turned off. A link to a channel that has since been deleted says so instead of quietly using the whole server. A channel or category that you or WordCounter can't see can't be picked, looked up or reset, and where one is saved already the page shows its ID instead of its name. What was counted in channels like that is one "Hidden channels" row wherever counts are listed by channel. The member and leaderboard pages show only the keywords on the server's list now: one that was removed is left out, and is back with its counts if it is added again. The dashboard also lists the servers you manage that don't have WordCounter yet, each with a button to add it. A link to the site shared in Discord shows screenshots and buttons to add WordCounter, see the commands, open the dashboard or join the support server.
- **Server analytics** (the dashboard's Analytics page, for members with Manage Server). Daily messages, words, voice time, attachments and emojis over the last 7, 30 or 90 days, the top channels and keywords, the busiest hours, and which commands are used most, as charts with the numbers in a table under each. It shows totals only, never a member, and only what the server counts now: metrics that are off, channels that aren't counted, and the members, roles and bots the server leaves out aren't in it. Some of that can't be told apart once it is added up: what was counted in threads, or from webhooks and bots that have left, before they were left out stays in, and commands are counted for everyone. Nothing from a channel that you or WordCounter can't see is on it, so a manager who sees more channels can get higher numbers. Days and hours are in the server's time zone. Hours and commands are counted from the version that added the page, and kept for 90 days; `/analyze_chat` doesn't fill in past hours. The busiest hours take in a channel's day only when at least 5 people wrote in it, so they don't tell when one person is around, and a small server may see none. The charts are drawn on the server, and the page runs no script. WordCounter's owner has a page with every server added together, at `/dashboard/owner/analytics`; for anyone else that address answers as a page that doesn't exist.
- **Settings** (`/settings`). Track the whole server with an ignore list, or only the channels and categories you pick. Manage keywords and give each its own rule (whole word, inside words or a pattern; exact case; once per message; which channels, even ones nothing else is counted in; whose messages; a milestone post, a reply or a reaction). A server can have up to 500 keywords. A keyword you remove keeps its counts, but no answer, leaderboard or page names it until you add it again. Turn each kind of count on or off, choose how words are counted (skip links, mentions, custom emojis, code, short words), who and where counts (threads, forums, voice chats, bots, webhooks, edits and deletes, ignored roles and members, command prefixes), whether voice time is counted and whether muted, deafened or lone members count, and how lookups answer (privately, only in command channels, default time frame, time zone, members who left, global numbers), or press a quick setup: Keyword tracker, Full analytics or Silent tracking. Every page shows where you are (Settings › Keywords › `bruh` › Channels) with Back and Back to overview, and a channel or category you can't see is shown by its ID, not its name. Reset all counts for a member, a channel or both, or reset the whole server: its stats and settings, its swear jar, or both, after you pick which. Servers that used WordCounter before the counting rules see a one-time note at the top of `/settings` and the dashboard's settings page, and privately after the next command of each member with Manage Server (who can run `/analyze_chat`): everything carried over and counts as before, and re-analyzing is optional, for day-by-day counts of older messages. Who has seen it is saved in the database (the `update_notice_seen` table: user, server, time), so a restart never shows it twice. A manager hides it everywhere, and it hides itself for everyone once a whole-server `/analyze_chat` finishes after a server-wide reset (Allow re-analysis for everyone, resetting all counts, or resetting the stats and settings); a reset alone keeps it. Hiding it deletes the server's seen records.
- **A hello when it joins.** WordCounter posts a short welcome with its banner in the server's system channel, or else in the first channel where it can post a picture (an age-restricted one only when there is no other): how to turn counting on, `/help`, and Botzilla and its game from the same lab. Nobody is pinged.
- **Server banner** (`/banner`, or the dashboard's Server banner page). Off until someone with Manage Server turns it on. WordCounter draws a 960 x 540 picture of the server's top members by messages or words, by voice time and overall (each with their server display name and avatar), and its totals (members, bots left out, and messages or words and voice time), over a time frame you pick (today, the last 7 or 30 days, this month or all time), and keeps it as the server's Discord banner. It looks again every 15 minutes to once a day (30 minutes unless you choose) and sends a new banner only when what it shows changed; Discord's own rate limits and errors make it wait longer each time, up to an hour. Choose what it shows, the colour and the title, and press Preview to see it now, even before the server can show it. Discord shows a banner only from Server Boost Level 2 (7 boosts), and changing it needs Manage Server, which isn't in WordCounter's invite: give it to WordCounter's role to use the banner. Without either, or while the server's tracking is off, it waits, and starts again by itself. Anyone can see a server's banner, so it only counts messages and voice time in channels that @everyone can see; in a server that shows its channels only to a role, that leaves it empty. Members who left, and the members and roles the server doesn't count, aren't shown. Turning it on replaces the server's banner, and turning it off leaves the last one up.
- **Swear jar** (`/swearjar`). Off until someone with Manage Server turns it on in `/swearjar settings`. Every swear costs, and debt is only paid back by not swearing:
  - Swears are fined by tier: mild (1 unit), explicit (4) and slurs or the server's own words (10). A message is fined for at most its 3 priciest swears. Fines show as money ($0.25 a unit by default) or the server's own tokens.
  - The default list covers English swears and slurs, and Polish ones (with their word forms) for servers that turn Polish on. English is on by default and Polish is off; staff switch each language in `/swearjar settings` or on the dashboard, which shows one language's words at a time. Matching ignores case and accents and catches leetspeak (`sh!t`), stretched letters (`fuuuck`), spaced letters (`f u c k`) and starred words (`f*ck`). Staff can add, remove or move words, and put default words they removed back.
  - WordCounter reacts with 🫙 and posts nothing. In delete mode it deletes the message instead and shows a notice for 5 seconds saying why and what the fine was. Deleting or editing a message never refunds a fine, and an edit that adds swears is fined for what it adds, as long as the bot still has the message in memory (it keeps the newest ones since it started) and the message is less than 30 days old.
  - More than 3 fined messages in a minute doubles fines for 10 minutes (reaction 🚫).
  - A clean active day (5 or more messages, no fines, UTC) pays back 1 unit, with bonuses at 7 days in a row (+3), at 30 (+10) and every 30 days after that (+10). Members who never swear build up a wallet.
  - Optional roles: Potty Mouth for the week's most fined member (moves every Monday, UTC) and a clean streak role at 14 days. A server goal posts once when the jar collects enough.
  - It listens wherever tracking does, with exceptions per channel and a switch for age-restricted channels. `/analyze_chat swears` adds past swears to the Swears leaderboard without fining anyone. A later run reads only what isn't counted yet, such as a channel the bot couldn't read before or the older messages of one the jar began to listen in later, and nothing is counted twice.

## Commands

| Command | Who can use it | What it does |
| :--- | :--- | :--- |
| `/help [ephemeral]` | Everyone | A guide to every command, opening on a pixel-art banner, with a menu that jumps to a section, command names you can press, and invite links. Private where the server keeps lookups private, unless `ephemeral` is turned off, and always outside its command channels. Needs Attach Files where it's used (a private one is tried without it). |
| `/ad` | Everyone who can post in the channel | Posts a card about WordCounter with its pixel-art poster and invite links. In a server WordCounter is in, WordCounter posts it in the channel itself (no "used /ad" line) and confirms privately; the user needs Send Messages (Send Messages in Threads in a thread) and Attach Files there, and timed-out members are refused. In DMs, group DMs and servers with only the user install, it is the user's own reply. Where the server picked command channels, only members with Manage Server can post it anywhere else. Once a minute per channel and three times in five minutes per person; a refused or failed try doesn't count. WordCounter needs Attach Files, and in its servers View Channel and Send Messages. |
| `/kept_data` | Everyone | Privately, what WordCounter keeps about you that stays even after a deletion request: whether this server doesn't count you, which of its keywords leave you out and whether its unfinished count of past swears does, and how many such entries other servers have (never their names), with the Privacy Policy's "What we keep after a deletion request". Works anywhere, DMs included. |
| `/count <what> [channel] [member] [timeframe] [from] [to] [show] [scope] [private]` | Everyone | Any count WordCounter keeps, for a channel, category, member or the whole server, over any time frame, as a total or a ranking. |
| `/leaderboard [channel] [metric] [timeframe] [private]` | Everyone | Leaderboards for words, messages, attachments, emojis, voice time, overall, keywords and swears, with the top three on a pixel-art podium. A channel or a category, and a time frame. Needs Attach Files. |
| `/stats user [user] [private]` | Everyone | Your stats card, or a member's (their words on WordCounter's flip counter), totals (voice time too, where it's counted) and monthly and per-channel history. A bot has stats only in a server that counts bots. Needs Attach Files. |
| `/keyword list [private]` | Everyone | The keywords this server tracks, with how each is counted, and whether tracking or keywords are off. |
| `/settings` | Manage Server | Tracking mode, channels, what's counted, keywords and their rules, voice time, replies, quick setups and data resets. |
| `/banner` | Manage Server | The server banner's settings and a preview: the top members and totals as the server's Discord banner, updated by itself. Needs Server Boost Level 2 and Manage Server for WordCounter. |
| `/analyze_chat single_user <target>` | Manage Server | Counts one member's past messages. |
| `/analyze_chat whole_server` | Manage Server | Counts past messages for every member not analyzed yet. |
| `/analyze_chat swears` | Manage Server | Adds past swears to the Swears leaderboard. Nobody is fined. |
| `/swearjar wallet [member]` | Everyone | A member's swear jar wallet or debt, clean streak and swears, with their jar drawn full of coins or IOU slips. Needs Attach Files. This and the next two answer only the person who asked where the server keeps lookups private, and outside its command channels. |
| `/swearjar top` | Everyone | Who swears most, owes most, saved most and has the longest clean streak. |
| `/swearjar goal` | Everyone | What the swear jar is saving up for. |
| `/swearjar settings` | Manage Server | Turn the swear jar on, and set fines, words, channels, roles and a goal. |
| `/owner sync <Global/Guild>` | Administrator | Send the command list to Discord: everyone's commands everywhere, or `/owner` itself to the servers in `ALLOWED_GUILDS`. The bot never does it by itself, so run it after a release that changes a command. |
| `/owner sync_clear <Global/Guild>` | Administrator | Empty the bot's own copy of those commands, so that the next sync takes them off Discord. Nothing changes on Discord until then. |
| `/owner ext <load/unload/reload> <extension>` | Administrator | Load, unload or reload one part of the bot. `OwnerCommands` can't be unloaded, only reloaded. |
| `/owner cogs` | Administrator | Reload every loaded part of the bot but the website, and load any new ones. |
| `/owner delete_data <User/Server> <id>` | Administrator | Find everything stored under a user's or server's ID in every table, and delete it once you confirm. An ID is only looked for as the kind you pick, and an ID that belongs to a server, channel or role WordCounter can see is refused when you pick User. Someone who deleted their Discord account is still found by their ID while anything is stored under it. A user's place on a server's "don't count this member" list, and on the list of members a keyword leaves out, stays, so they aren't counted again (the Privacy Policy's "What we keep after a deletion request"); the panel and the result say what stayed. A past swears run that hasn't ended, in any server, notes a deleted user's ID until it ends, so a restart doesn't count them again; the result says so. A keyword's "only count these members" list doesn't keep them. Deleting a server's ID deletes all of its lists. What the bot holds in memory for the ID is dropped too, even when no row is left to delete. |
| `/owner export_data <User/Server> <id> [public]` | Administrator | A text file (zipped when it's over 8 MB) with every row stored under the ID, table by table, and a ban on the ID (without who added it), sent only to you, or posted in the channel with `public`. What doesn't fit an upload even zipped, or is more than 1,000,000 rows or 128,000,000 characters, has to be exported from the database by hand. |
| `/owner stats_panel [channel] [remove]` | Administrator | Post WordCounter's live stats in a channel, or move the panel there if this server already has one. The panel is a pixel-art card with the numbers on it and the same numbers in text under it: servers, unique users (each person once, bots never counted, the same count the home page shows), slash commands, words and messages counted, latency and how long WordCounter has been up since it last started. It is edited every 5 minutes, posted again if its message is deleted, and forgotten if its channel is deleted (one deleted while WordCounter was offline is noticed once it's back) or WordCounter leaves the server. A panel that can't be updated (a lost permission, say, or an error from Discord) is tried again less and less often, from 10 to 15 minutes at first to about an hour, until an update works; posting it again with `channel` starts it fresh. Use either `channel` or `remove`, not both. With no options it says where the panel is, and `remove` deletes it. |
| `/owner kept_data <User/Server> <id>` | Administrator | After a deletion, post in the channel what WordCounter still keeps under the ID (a ban from WordCounter, servers' choices not to count the user, and past swears runs that leave them out until they end) and why, quoting the Privacy Policy's "What we keep after a deletion request" and the GDPR articles it relies on. Refuses until everything a deletion removes is gone. |
| `/owner blacklist <Add/Remove/List> [kind] [id] [reason]` | Administrator | Ban a user or server from WordCounter, lift a ban, or list them. A banned user's messages aren't counted, and their commands, buttons and dashboard answer that they're banned. In servers where the swear jar removes swearing, it still removes theirs, without a fine. Adding a ban deletes their data once you confirm. You can't ban yourself, an owner of WordCounter or a server in `ALLOWED_GUILDS`. |

Right-click menus:
- **User Stats**: right-click a member, then Apps > User Stats.
- **Keyword Counts**: right-click a member, then Apps > Keyword Counts, for how often they said each keyword, server-wide or in this channel, over any time frame.
- **Message Stats**: right-click a message, then Apps > Message Stats, for how many words it has, whether it counts here or why not, and the words, attachments, emojis and keywords it counts for, with anything else in it listed apart.
- **Track a Word** (Manage Server): right-click a message, then Apps > Track a Word, to pick words from it to count as keywords.
- **Swear Jar**: right-click a message, then Apps > Swear Jar to see its fine.

## Self-hosting

### Requirements
- Python 3.14 (the bot is written for 3.14 only; the host and CI run it)
- A MySQL 8 (or MariaDB 10.5+) database for WordCounter, separate from Botzilla's
- A [Discord application](https://discord.com/developers/applications) with the **Message Content**, **Server Members**, and **Presence** intents turned on (Presence is used for the home-page developer card). The voice states intent, for voice time, isn't privileged and needs no switch

### Install

1. Clone the repository:
   ```bash
   git clone https://github.com/Megildur/WordCounter.git
   cd WordCounter
   ```

2. Create a virtual environment:
   ```bash
   python -m venv .venv
   # Windows:
   .\.venv\Scripts\activate
   # Linux/macOS:
   source .venv/bin/activate
   ```

3. Install dependencies:
   ```bash
   pip install -r requirements.txt
   ```

4. Create a `.env` file in the project root:
   ```env
   API_TOKEN=your_bot_token_here
   BOT_SERVER=https://discord.gg/prUsgFHvRS
   BOT_WEBHOOK_URL=https://discord.com/api/webhooks/...
   ALLOWED_GUILDS=123456789012345678,987654321098765432
   BASE_URL=https://wordcounter.dev
   WEB_PORT=8080
   DISCORD_CLIENT_SECRET=your_client_secret_here
   SESSION_SECRET=a_long_random_string
   MYSQL_HOST=your_mysql_host
   MYSQL_PORT=3306
   MYSQL_USER=wordcounter
   MYSQL_PASSWORD=your_mysql_password
   MYSQL_DB=wordcounter
   ```
   - `API_TOKEN`: your bot token.
   - `BOT_SERVER`: support server invite shown in help and error messages.
   - `DEVELOPER_INVITE_URL`: optional, the invite on the home page's developer card. It is `https://discord.gg/2X4fUapJ` if it isn't set.
   - `SUPPORT_EMAIL`: optional, the support address shown next to it on the website, in help and in error messages. It is `support@wordcounter.dev` if it isn't set.
   - `BOT_WEBHOOK_URL`: optional webhook that gets a message when the bot joins or leaves a server.
   - `ALLOWED_GUILDS`: servers where the `/owner` commands (administrators only) are available, as server IDs separated by commas. Anything else in the list is skipped.
   - `BASE_URL`: the public address of the website, without a trailing slash. One that names no `https://` or `http://` counts as `https://`.
   - `WEB_PORT`: the port the website listens on. If it isn't set, or isn't a number from 1 to 65535, `SERVER_PORT` is used, then `8080`. `WEB_HOST` defaults to `0.0.0.0`.
   - `DISCORD_CLIENT_SECRET`: from **OAuth2** in the Developer Portal. Without it the website still runs, but logging in is turned off.
   - `SESSION_SECRET` and `SESSION_SECRET_PREVIOUS`: `SESSION_SECRET` (at least 32 random characters) signs login cookies, CSRF tokens and OAuth states via isolated HMAC subkeys. It is required on https: without it website logins stay closed there, while a local http copy signs with a hash of `API_TOKEN`. Set `SESSION_SECRET_PREVIOUS` to the old value while rotating keys so active sessions stay valid without logging people out.
   - `ACTIVITY_FLUSH_SECONDS`: how long the counts from new messages wait in memory so they are written to the database together, `2` if it isn't set or isn't a finite number. `0` writes every message at once. A crash or a kill can lose the counts from the last few seconds. When a save fails, as while the database can't be reached, they stay in memory and are tried again after a wait that grows to a minute; up to 50,000 changes are kept, with a row's additions merged into one as they come, so an outage of hours normally loses no count.
   - `CLIENT_IP_HEADER` and `TRUSTED_PROXY_CIDRS`: optional, turning on limiting requests for each visitor's address. Give `CLIENT_IP_HEADER` `cloudflare` behind Cloudflare: it reads `CF-Connecting-IP` on connections from Cloudflare's published address ranges or carrying a verified enforcing `X-Origin-Secret` (for NATted origins), and otherwise limits nothing by address, because the connecting address can be one shared by every visitor. Give it `peer` if nothing stands in front of the website, or a custom header name paired with `TRUSTED_PROXY_CIDRS` (comma-separated trusted proxy CIDRs): the last address in it that isn't one of those proxies is the visitor's. Without `CLIENT_IP_HEADER` nothing is limited by address.
   - `ORIGIN_SECRET` and `ORIGIN_SECRET_MODE`: optional, for a website behind Cloudflare whose server address can also be reached directly. Add a Cloudflare request-header rule (Rules > Transform Rules > Modify Request Header) that sets `X-Origin-Secret` to a long random value on every request to your domain, and give the same value to `ORIGIN_SECRET`. When `ORIGIN_SECRET` is set, `ORIGIN_SECRET_MODE` defaults to `enforce` (requests without the secret get a bare 403). Set `ORIGIN_SECRET_MODE=log` explicitly while testing a new rule; switching to `enforce` before the rule exists takes the website down for everyone. The start-up log says which state is in force (off, logging or enforcing), and while enforcing it notes the first few refusals and then how many were refused, at most every 10 minutes.
   - `MYSQL_HOST`, `MYSQL_PORT`, `MYSQL_USER`, `MYSQL_PASSWORD`, `MYSQL_DB`: the MySQL database WordCounter keeps everything in (the same names Botzilla uses). Give it its own database; WordCounter creates its tables on first start. `MYSQL_PORT` defaults to 3306, also when it isn't a number from 1 to 65535, and `MYSQL_DB` to `wordcounter`.
   - `MYSQL_POOL_MAX`: optional, the most MySQL connections open at once, so that many database reads and writes can run side by side: `4` if it isn't set, and kept between `1` and `15`. Two of them (or the only one, when it is `1`) stay open even while the bot is quiet, so the first commands after a start don't wait for a new connection. Each one counts against the database user's connection limit on the host (5 on Wispbyte), so keep it below that limit.
   - `MYSQL_SSL_MODE` and `MYSQL_SSL_CA`: optional TLS for the database connections. `MYSQL_SSL_MODE` is `disabled` if it isn't set (no TLS); `required` encrypts without checking the server's certificate (for a self-signed one), `verify_ca` also checks it against `MYSQL_SSL_CA` (a CA file; the system's CAs when it is empty) and `verify_identity` also checks the host name. With a TLS mode a server that has no TLS is refused at connect, and the start checks the first connection is encrypted; any other value stops the start. A handshake that can't succeed (no TLS on the server, a certificate that doesn't check out) stops the start with the error instead of being waited on as an outage. The Wispbyte MariaDB (11.1.6) reports `have_ssl=DISABLED`, so leave it `disabled` there until TLS is turned on on the database host. On Windows, asyncio's default `ProactorEventLoop` can't run asyncmy's TLS upgrade: every TLS mode fails with `[WinError 87] The parameter is incorrect`, even against a server with TLS, so keep it `disabled` for a bot run on Windows (Linux hosts are not affected).
   - `DNS_RESOLVER`: optional. Address lookups for Discord and the website's outgoing requests go through aiodns, without a thread each; `threaded` uses aiohttp's thread-pool lookups instead (also used, with a warning, if aiodns can't start).
   - `UVLOOP`: optional. On Linux the bot runs on uvloop's faster event loop; `0` keeps asyncio's own. Windows always uses asyncio's own, because uvloop has no Windows build. Stopping the bot with SIGTERM or SIGINT closes it as cleanly as Ctrl+C, also in the middle of a wait for the internet or the database. A stop usually takes a second or two: the website and the Discord connection close first, then each part saves what it holds, and the waiting counts are written before the database closes. Every wait in it has a limit, so it ends within 10 seconds even when the database stops answering (what couldn't be written then is logged as lost).

5. Run the bot:
   ```bash
   python main.py
   ```
   A start while the host has no internet or the database is down doesn't fail: the website comes up first, then the database and the Discord login are each tried again with a wait that doubles from 2 s up to 60 s (with jitter), for as long as it takes, and the bot carries on by itself once they answer. A wrong `API_TOKEN`, privileged intents that aren't turned on, a refused database login, a missing database, a TLS handshake that can't succeed (with the database or Discord) or a wrong setting still stop the start at once. While WordCounter runs, an outage of the database, Discord or the network is one warning in the log, a summary every five minutes while it lasts and one line when it's over (`cogs/utils/resilience.py`), instead of a traceback for every message, reconnect and loop run; errors that aren't an outage are logged in full as before. New messages keep being counted during a database outage, from the last tracking settings, keywords and swear jar settings read before it, and their counts are saved once the database is back.

   An uptime monitor can poll `GET /health` on the website: it answers `200` with `{"status": "ok", "discord": "ready", "database": "ok"}` when the bot is connected to Discord and the database answers, and `503` with `"degraded"` (and `"starting"` or `"error"` for the part that isn't) otherwise. Discord counts as `"starting"` until its servers are loaded and whenever the connection to it is lost, and the database as `"error"` until its tables are ready. While the bot shuts down it answers `503` with `{"status": "draining"}`, so a restart doesn't look like a fault. It is never cached, names nothing else, and asks the database at most once every 5 seconds however often it is polled. Poll it at `BASE_URL`, because with `ORIGIN_SECRET` enforcing, a request that doesn't come through Cloudflare is refused.

   A link to a public page shared in Discord unfolds into a component-embed preview: each page's `<head>` links `/embed/<page>.json` (`web/link_preview.py`), which holds the page's banner on top (the same picture as its `og:image`, with the same `?v=`), its header, link buttons (to add the bot, the commands, the dashboard and the support server, `BOT_SERVER`, with the source code, the terms and the Privacy Policy in a menu on the home page's), sections that fold open (what WordCounter does on the home page's, every command by group on the commands') and, on the home page, screenshots. Every picture's address has a `?v=` made from its file, so a redrawn one shows at once. The JSON is built from `BASE_URL` the first time each page's preview is asked for, so it reads no database and still answers during an outage. The dashboard's first page (`/dashboard`) answers anyone who isn't logged in, Discord included, with a page that says what it is for and has a **Log in with Discord** button, so a shared link has a preview; it names no server and no person, and `robots.txt` lets a preview crawler read that one address while the page itself asks search engines not to list it. Every page under it still sends a signed-out visitor to the login. The Open Graph and Twitter tags stay on every page for other apps, and for Discord when a preview can't be shown. Discord keeps a preview for about 30 minutes, so check a change by pasting the link with a new query string (`?v=2`).

6. Invite the bot to a server in `ALLOWED_GUILDS`. In the Developer Portal, under **OAuth2 > URL Generator**, pick the `bot` and `applications.commands` scopes and these permissions (integer `277295131712`):
   - View Channels, Read Message History, Send Messages, Send Messages in Threads, Connect (for reading tracked voice channel chats in `/analyze_chat`)
   - Embed Links, Attach Files, Add Reactions, Use Slash Commands
   - Manage Messages (swear jar delete mode), Manage Roles (swear jar roles), Mention Everyone (swear jar goal pings)
   - Not in the link: Manage Server, which only the server banner (`/banner`) needs. A server that turns the banner on gives it to WordCounter's role.

   ```text
   https://discord.com/oauth2/authorize?client_id=YOUR_CLIENT_ID&permissions=277295131712&scope=bot+applications.commands&integration_type=0
   ```

   `/analyze_chat whole_server` can read private archived threads only if the bot has **Manage Threads** or was added to those threads.

7. Set up website logins. In the Developer Portal, under **OAuth2 > Redirects**, add `BASE_URL` followed by `/callback`, for example:
   ```text
   https://wordcounter.dev/callback
   ```
   The website starts with the bot and asks Discord who you are and which servers you are in (the `identify` and `guilds` scopes). The server list is only used to show the servers you manage on the dashboard, and is kept in memory for an hour.

8. Sync slash commands. In a server listed in `ALLOWED_GUILDS`, send:
   ```text
   !wcquicksync
   ```
   then run `/owner sync sync_type:Guild` (or `Global` to publish everywhere).

### Tests
The offline checks are in `tests/` and need no `.env`, network or database. Run them all from the repo root:
```bash
python tests/run_all.py
```
Up to eight run at once (`--serial` runs them one at a time). It prints each failing check and the totals, and exits with an error if any failed. GitHub Actions (`.github/workflows/ci.yml`) runs them on Python 3.14 for every push to `development` or `main` and every pull request, after installing `requirements.txt` and compiling the code.

### Formatting and linting
The code is formatted and checked with [Ruff](https://docs.astral.sh/ruff/), pinned in `requirements-dev.txt` (a tool for working on the code; the bot doesn't need it to run). The settings are in `ruff.toml`: lines up to 120 characters, double quotes, Python 3.14 syntax, the lint rules that find bugs (unused or undefined names, bugbear, blocking calls in async code, logging mistakes), and pyupgrade, which keeps the code in Python 3.14's own syntax (`list[int]`, `X | None`, `TimeoutError`, `datetime.UTC`). Before committing, run from the repo root:
```bash
pip install -r requirements-dev.txt
ruff format .
ruff check .
```
`ruff check --fix .` fixes what it safely can. The formatter never splits or wraps strings and comments, so text stays one piece. CI runs both checks on every push and fails if a file isn't formatted or a rule is broken. The commits that only reformatted the code are listed in `.git-blame-ignore-revs`, which GitHub's blame view skips; to skip them locally too, run `git config blame.ignoreRevsFile .git-blame-ignore-revs` once.

## Support

Questions, bug reports and ideas go in the [support server](https://discord.gg/prUsgFHvRS), or by email to [support@wordcounter.dev](mailto:support@wordcounter.dev).
