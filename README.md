# myIPTV

Kodi add-on for IPTV services: M3U/M3U8 lists and Xtream Codes panels. Browse Live TV, Movies and Series, watch
past programmes (catch-up), see the TV guide, record channels, build your own channel lists, hide groups or
channels (also in bulk, by prefix) and search everything at once.

Install it from the 5 Star repository: <https://github.com/5-star/repository.5star>

Menus and search read a local database; the services are downloaded when you add them, every few days (setting) or
when you ask. The guide, catch-up programmes and the episodes of an Xtream series are asked of the service only when
you open them.

## Database: Local or MySQL

Everything the add-on keeps (services, custom lists, hidden groups and channels, "show hidden", the downloaded lists,
catch-up and Xtream indexes, recordings) is in one database with the tables of the MyIPTV site, in one of two places
(*myIPTV settings → Database*):

- **Local** (default): an SQLite file on this Kodi (`myiptv.db` in the add-on's data folder). The add-on creates it
  and keeps its tables equal to the schema; data of versions before 1.20 (old tables, `sources.json`,
  `playlists.json`) is moved into it on the first start, and the old files are deleted. MySQL is never used.
- **MySQL**: only the MyIPTV site's database, shared with the site and with other Kodis set up the same way; nothing
  is kept locally. Fill in server, port, user, password and database name and use **Test the connection**. The tables
  are created on the server by the site's scripts (`Scripts/002_CreateDatabase_MySql.sql`, `004_XtreamNames.sql` and
  `005_Recordings.sql`); the add-on never changes them. Each Kodi only sees and runs its own recordings. If the server
  cannot be reached the add-on says so and does nothing until it can.

The recordings of the recording server that are taken off the list, and the ones myIPTV asked for (to mark the
channel being recorded), are kept in the same database (`HiddenChannels`, under the reserved ids `~rec-hidden` and
`~rec-mine`), so on MySQL every Kodi sees the same list. What only matters while Kodi runs (the play queue for channel
up / down, the last search, a few-second cache of the server's list) is kept in memory and never written to disk.
The add-on's data folder keeps only `settings.xml`, plus `myiptv.db` in Local: any other file there (old versions'
files, and in MySQL the local database) is deleted when the add-on opens, once the chosen database answers.

A catch-up recording is asked of the archive with the same minutes before and after as a live one, and is named after
the day and time the programme was broadcast, not when it was recorded (on the recording server too, which gets that
time as `aired`).

A live channel's context menu also has *Schedule recording...*: it asks for the day, the start time and the end time
(an end before the start means the next day; at most 12 hours) and records the channel then, locally or on the
recording server.

The connection uses TLS whenever the server offers it, so MySQL 8 and 9 accounts (`caching_sha2_password`) work as
they are. The bundled [PyMySQL](https://github.com/PyMySQL/PyMySQL) driver (MIT licence) is in `resources/lib/pymysql`.
