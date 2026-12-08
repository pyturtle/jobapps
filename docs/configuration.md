# Configuration

There are two kinds of settings. `config.yaml` says what to look for and is tracked by git. Your
personal files hold who you are and are git-ignored.

## config.yaml

The file is commented, so this table is only a map. Values in brackets are what the repository
ships with.

| Key | What it controls |
|---|---|
| `daily_count` | how many jobs are shown as Up next, and the most new postings let onto your list in a day (10) |
| `queue_size` | once this many jobs are waiting (30), a new posting joins only if it outranks the last of the best 30. Answers are drafted ahead for the best 30 |
| `company_cooldown_days` | companies you have had in this many days (30) are skipped while there are enough others |
| `max_per_company` | jobs from one company waiting on your list at once (1) |
| `sources` | public internship lists to fetch |
| `boards` | employers' own Greenhouse, Lever, Ashby, Workday and SmartRecruiters boards to poll |
| `filters` | which postings are considered at all: `max_age_days` (90), `stale_after_days` (21), categories, title regexes, terms, degree, locations, companies |
| `scoring` | points for recency (`recency_max` 40 for a posting from today, halving every `recency_half_life_days` 7, then `recency_stale_per_week` 2 off for each week past `stale_after_days`), readable forms, category, term, location, title keywords and favourite companies |
| `fit` | how many postings are read (`shortlist`, 80), points for skill overlap (`skill_points`, 30), `max_years_required` (2) |
| `screen` | the Claude screen: `enabled`, how many postings (`top`, 25), its `weight` (40) and the lowest fit kept (`min_fit`, 30) |
| `reach_companies`, `max_reach_per_day` | companies to count as stretch roles, and how many stretch roles join the list in a day (2) |
| `max_outside_canada_per_day` | jobs outside Canada that join the list in a day (1); `null` removes the limit |
| `research` | Claude lookups for postings JobApps can't read: `enabled`, `model`, `budget_usd` per lookup (0.3), `max_per_day` (6) |
| `discover` | optional Claude web search for postings the lists missed (off) |
| `server` | `daily_at` ("07:30"), `port` (8765), `allowed_logins` (the tailnet accounts let in; empty means the account this PC is signed in to), `allowed_hosts` (extra names the dashboard may be opened under) |
| `drafts` | `backend` (`auto`, `api`, `claude-cli` or `none`), `model`, `effort`, `parallel`, `timeout_seconds` |
| `browser` | the browser `ja apply` drives (`msedge`) |
| `notes` | files on this PC or pages on the web read with `background.md` for every draft and screen (none) |
| `hackathons` | the Hackathons tab: `places`, `sources`, `skip` and `enabled` (see below) |

### Aiming it at a different search

The shipped settings look for Summer 2027 software and AI internships in Canada. To change that,
edit:

- `sources` and `boards`, for where postings come from
- `filters.title_include`, `filters.title_exclude`, `filters.categories` and
  `filters.exclude_terms`, for which roles are considered
- `scoring.locations`, `scoring.terms` and `scoring.title_keywords`, for what is preferred
- `max_outside_canada_per_day`, which assumes you are applying from Canada

### Reading more than background.md

`notes` lists files and pages whose text joins your notes in every draft and screen, under a heading
that names each one:

```yaml
notes:
  - more-notes.md                             # a file in this folder, read as it is each time
  - https://www.nathan-nguyen.dev/llms.txt    # a page: fetched once a day, the last copy kept
```

A page is fetched by the daily run, or now with `ja notes --refresh`, and its copy is kept under
`data/notes/`, so a day the page can't be reached still has the last one. A page must be plain text or
Markdown; an HTML page is refused and the copy kept. `ja notes` and the Setup page say where each
source stands. Before a page is online, `ja notes --copy FILE` keeps a copy from a file instead, and the
page replaces it as soon as it can be fetched.

The shipped entry is the author's portfolio, which publishes itself as one text file. A site built the
same way can do the same, and anything else about you that lives in a file can simply be listed.

### Hackathons to apply to

The Hackathons tab shows the big in-person events in `hackathons.places`, read from `hackathons.sources`
once a day. An event is placed by the city and state its site gives, and kept only when that is one of
your places; it is on the list only when a count a site publishes reaches `min_size`.

```yaml
hackathons:
  places:
    - name: San Francisco Bay Area
      states: [CA, California]
      cities: [San Francisco, Berkeley, Palo Alto, San Jose]   # the shipped list is longer
      words: [bay area, silicon valley]
    - name: Elsewhere in California
      min_size: 800                    # a place can set its own bar
      states: [CA, California]
      words: [university of california, ucla]
    - name: Ontario
      states: [ON, Ontario]
      words: [toronto, waterloo]
  min_size: 300                        # people at its last edition, signed up, or going; 0 lists everything
  always: [MakeUofT]                   # names to list whatever their size
  ahead_days: 150                      # how far ahead a big yearly one nobody lists yet is shown; 0 = never
  sources:
    - {type: cerebralvalley}           # cerebralvalley.ai's hackathons and its San Francisco calendar
    - {type: mlh}                      # Major League Hacking's current season
    - {type: luma, slug: sf}           # a Luma city page or calendar, by its name in the address
    - {type: devpost, search: [San Francisco, California, Toronto, Ontario]}
  skip: [high school, teens]          # leave out events whose name, host or audience has one of these
```

An event is in a place when its city is one of the place's `cities`, or, for a place with no cities,
its state is one of its `states`. The first place that fits names the event, so list the small place
before the state that holds it. Devpost prints only a venue, so its events are matched on the words in
it, a place's `words` included; one whose venue names no place is placed by the search that found it,
and its row says so. Luma pages carry every kind of event, so only names that say hackathon (or hack
night, buildathon, build day) are kept. Online events and events that have ended are left out. A state's
two letters count only in capitals, so Ontario's "ON" is never the word "on".

How big an event is comes from the sites, never from a guess. It is the most of three counts: the people
who took part in its last edition on Devpost (found by its name without the edition's number or year, so
"Hack Western 13" finds "Hack Western 12"), the people signed up for this one on Devpost, and the people
Luma says are going, or has room for. The row shows the count it used. An event with no count anywhere
is left out with the small ones, under the tab's "left out" count, where it can still be marked. Devpost's
counts are of people who joined an event's page there, which is usually fewer than came.

Once a week JobApps also reads the in-person hackathons Devpost lists as ended over the last year, for the
same searches. That is where last editions come from, and it is how a big one is known before this year's
edition is listed anywhere: within `ahead_days` of last year's dates a year on, it is shown as expected,
and says the dates are last time's. A mark you put on an expected row moves to the real listing.

### Choosing how Claude is called

`drafts.backend` is `auto` by default: it uses `ANTHROPIC_API_KEY` if that is set, then the `claude`
command if it is installed, and otherwise nothing. With no backend, postings are not screened and
the dashboard shows the prompts in place of drafts. Looking up unreadable postings (`research`) and
`discover` need the `claude` command, because they use its web search.

## Your files

These are created from templates the first time JobApps runs. The dashboard's Setup page edits all
of them, so you rarely need to open them.

| File | What it holds |
|---|---|
| `profile.yaml` | everything typed into forms: name, contact details, address, links, education, work history, skills, citizenship, work authorization, sponsorship, preferences, EEO choices (decline by default), file paths, `writing_preferences` and `custom_answers` |
| `background.md` | notes the drafts may use as facts: what you are looking for, projects, experience, short true stories, things to always or never mention |
| `learned_answers.yaml` | answers you gave on forms, reused when the same question comes up |
| `resume.pdf` | your resume |

The more `background.md` says about why you did things and what you learned, the fewer
`[placeholders]` the drafts contain. The drafter is not allowed to make those up.

### custom_answers

A rule answers any question whose text matches a regular expression. Rules are checked before
remembered answers and the built-in rules.

```yaml
custom_answers:
  - match: "how many hours (per|a) week"
    answer: "40"
  - match: "security clearance"
    answer: null        # always leave this one for me
```

### writing_preferences

Standing instructions for every draft, in your own words:

```yaml
writing_preferences:
  - "Use my internship before any hackathon project."
```

They change how answers are written. They cannot add facts.
