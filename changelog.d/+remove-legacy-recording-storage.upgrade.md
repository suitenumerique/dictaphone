⚠️(frontend) export legacy browser drafts before upgrading

Users need to opload or download any local IndexedDB recording drafts
from the recordings list using the previous release. After upgrading,
the web app can only recover local drafts stored in OPFS.
It has been a couple of weeks since the release that introduced
this change, so it should be fine.
