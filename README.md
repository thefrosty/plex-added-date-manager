# Plex Added Date Manager

App that interacts with the Plex API to modify "Recently Added" date values.

![Plex Added Date Manager](.github/recently-added-manager.png?raw=true "Plex Added Date Manager")

## Setup Instruction (Docker)

```docker
services:

  recently-added-manager:
    image: thefrosty/plex-added-date-manager:latest
    container_name: recently-added-manager
    restart: unless-stopped
    environment:
      - PLEX_BASE_URL=https://192-168-1-20.<cert-id>.plex.direct:32400
      - PLEX_TOKEN=your_plex_token_here
      - PLEX_VERIFY_SSL=True
      - PLEX_MOVIE_SECTION_ID=3
      - PLEX_TV_SECTION_ID=2
      - PLEX_MUSIC_SECTION_ID=9
      - PLEX_PAGE_SIZE=20
      - PLEX_TIMEZONE=America/Los_Angeles
    ports:
      - 127.0.0.1:8501:8501
    volumes:
      - plex-added-date-manager:/app/data

volumes:
  plex-added-date-manager:
```

Open `http://localhost:8501` on the machine that runs Docker. See [Security](#security) before you open the app to other
devices.

The volume holds the change log that makes Undo work. Without it, the log is lost when the container is replaced.

## Setup Instructions (local)

Run the app in a container so its Python environment stays off the host.

1. **Create your env file** from the example and fill in your Plex server:
   ```bash
   cp .env.example .env
   ```
2. **Start the app:**
   ```bash
   docker compose up --build
   ```
3. **Open** `http://localhost:8501`.

`PLEX_BASE_URL` is requested from inside the container, so it has to be an address the container can reach. For Plex on
this machine, use `http://host.docker.internal:32400`. For Plex on another machine, use that machine's address, for
example `http://192.168.1.20:32400`.

When Plex requires secure connections, its certificate is issued for a `plex.direct` name. Use that name as
`PLEX_BASE_URL`. A raw IP address fails certificate verification.

`PLEX_VERIFY_SSL` checks that certificate, and it is on unless you set it to `False`. With `False`, the app accepts any
certificate, so another device on the network could pose as Plex and collect your token. Prefer the `plex.direct` name.

Plex explains [how to find your token](https://support.plex.tv/articles/204059436-finding-an-authentication-token-x-plex-token/).
A token found this way is temporary, so replace it if the app reports a 401 error.

`PLEX_MOVIE_SECTION_ID`, `PLEX_TV_SECTION_ID`, and `PLEX_MUSIC_SECTION_ID` set the library selected when each tab opens.
Movie and TV default to `1` and `2`. Leave the music id blank to open the first artist library. Each tab also has a
section menu for the other libraries of that type.

`PLEX_PAGE_SIZE` is the page size selected on first load. It must be `20`, `50`, or `100`, and it defaults to `20`.

`PLEX_TIMEZONE` is an IANA timezone name, such as `America/Los_Angeles`. Added dates are shown and saved in that zone.
It defaults to `UTC`.

`PLEX_DATA_DIR` is the folder for the change log. It defaults to `data` in the app folder, which is `/app/data` in the
container. If the app cannot write there, dates are read-only.

Stop the app with Ctrl+C, then:

```bash
docker compose down
```

## Usage

Movies, TV Series, and Music each load one page at a time. Page size is 20, 50, or 100. Sort by added date, title, or
year, and filter by year. "Title contains" narrows the items on the current page. The Music tab lists albums in an
artist library.

Select items across pages and apply one added date to the whole selection. "Select page" and "Clear page" act on the
items you can see. "Select results" selects everything that matches the filters, on every page. Changing the library
clears the selection. A batch is written only after you confirm the number of items, the date, and the lock.

"Lock added date" tells Plex to keep that field. When it is off, saving a date also unlocks the field.

Changing the date on a single item saves right away and keeps its time of day. A batch sets every item to midnight in
`PLEX_TIMEZONE`.

Turn images off when a page feels heavy.

## Undo and interrupted batches

The app saves each item's date, time, and lock before it changes them. "Recent changes" at the bottom of the page lists
the latest edits, and Undo puts the old values back. Items whose date changed again after the edit are left alone.

A batch keeps going if you use other controls while it runs, and Stop pauses it. If the tab closes, the token is
refused, or Plex stops answering, the page offers to resume the batch or end it where it is.

Undo covers changes made with this app. Before a large batch, also check that Plex has a
[recent database backup](https://support.plex.tv/articles/202485658-restore-a-database-backed-up-via-scheduled-tasks/).

## Security

**The app has no login.** Anyone who can open the page can change dates in your libraries. That is why the examples
publish the port on `127.0.0.1`, which only the machine running Docker can reach. To use the app from other devices, put
it behind a reverse proxy that asks for a password, or connect through a VPN. Publishing `8501:8501` instead gives
everyone on your network access. Never expose the port to the internet.

**Your Plex token stays on the server.** The app sends it only to `PLEX_BASE_URL`. Posters are downloaded by the app, so
browsers do not need to reach Plex. Treat the token like a password, and keep `.env` out of version control.

**If you ran an earlier version that others could open, replace your token.** Poster links used to contain it. Change
your Plex password with
["Sign out connected devices after password change"](https://support.plex.tv/articles/account-requires-password-reset/)
ticked, then put a new token in your settings. This also signs out your players and your Plex server, so you have to
sign in to them again.

## Tests

```bash
pip install -r requirements-dev.txt
python -m pytest
```

The tests run against a small fake Plex server. They never contact a real one.

## Dependencies

List packages in `requirements.in`, or in `requirements-dev.in` for tools that only tests and CI need. The `.txt` files
are locked versions built from them with [pip-tools](https://pip-tools.readthedocs.io/) on Python 3.14:

```bash
pip-compile --allow-unsafe --generate-hashes --strip-extras --output-file=requirements.txt requirements.in
pip-compile --allow-unsafe --generate-hashes --strip-extras --constraint=requirements.txt --output-file=requirements-dev.txt requirements-dev.in
```

Dependabot opens a pull request each week when updates are available.

## License

This project is licensed under the MIT License. See the LICENSE file for more details.
