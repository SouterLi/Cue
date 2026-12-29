# Public protocol references

The application is an independent implementation. No private program source,
credentials, resource index, protobuf module or configuration was imported.

- Quark Cloud Drive web API (community reverse-engineered): https://github.com/wlor0623/quark-api
- PanSou search API: https://github.com/fish2018/pansou
- AList filesystem API: https://alistgo.com/guide/api/fs
- BitTorrent v1 metainfo: https://www.bittorrent.org/beps/bep_0003.html

`quark.py` implements the small, user-facing Quark web API subset needed by Cue:
QR login, directory listing/creation, share token/detail, share save, and task
polling. Quark's APIs are not an officially published personal-drive API; they
may change or rate-limit requests. `pansou.py` consumes a user-configured PanSou
HTTP endpoint and never bundles a public search instance.

No standalone stable official Douban watchlist API is assumed. The optional
connector parses the user's public movie-list HTML, checks pagination and declared
counts when present, and aborts on access restrictions or structural failures.
There is no CAPTCHA solver, proxy rotation, shared cookie or private API relay.

AList-compatible services must expose `/api/fs/search` and `/api/fs/get` and have
an appropriate index. API tokens are never forwarded to torrent download URLs.
HTTP redirects are not followed automatically: configure the final service URL.

External services retain their respective names, software licenses and terms.

Local iteration: use paginated `ListAllOfflineFiles` for task polling, with a bounded scan that resumes between polls. Legacy listing is only used when the server reports UNIMPLEMENTED. Optional `strip_prefix` maps search-index paths to the filesystem namespace; its value is user configuration.

Optional locally configured AList username/password can renew an expired session through `/api/auth/login`. Credentials remain encrypted and are excluded from connection responses. This uses the user-configured service, with no shared endpoint.
