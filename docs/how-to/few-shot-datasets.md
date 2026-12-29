# Fetch few-shot datasets

Use these commands to fetch recent episodes and write JSONL files for few-shot selection. For the output schema, see
`reference/few-shot-dataset-jsonl.md`.

## Before you start

- Ensure the `podcast` CLI is available (run `podcast --help`).
- For RSS 2.0, the importer expects an unnamespaced `<rss>` document root with a direct, unnamespaced
  `<channel>` child. It uses that RSS 2.0 structure even when the root omits `version`.
  Only direct, unnamespaced `<item>` children of the first such channel count toward the limit.
  Each needs an RSS title and a description from `<content:encoded>`, `<encoded>` or `<description>`.
- For Atom 1.0, the importer reads direct `entry` children of the Atom `feed`. Each needs a title
  and inline `content`, with `summary` as a fallback. Plain text (the default) is escaped for
  HTML output. Inline `type="html"` preserves the embedded markup. External `content src`,
  XHTML and other content types are skipped. The entry ID maps to `guid`. The first alternate
  link with a nonempty `href` supplies the episode URL (an omitted `rel` means alternate).
  Relative links inherit `xml:base` from the feed, entry and link in order, starting at the final
  feed URL after redirects or the supplied `--feed-url` for snapshots (RFC 3986 resolution, keeping
  empty path segments). The importer resolves links
  locally. An unusable HTTP(S) target leaves the link field empty.
- Wagtail/CMS endpoints must return a list under `items`, `results`, or `pages`.

## RSS feed examples

```bash
podcast rss-examples \
  --feed-url https://example.com/feed.xml \
  --output datasets/rss_examples.jsonl \
  --limit 25
```

To rebuild a corpus offline, supply the saved XML and its original feed URL:

```bash
podcast rss-examples --feed-file snapshots/feed.xml --feed-url https://example.com/feed.xml --limit 25
```

RSS shownotes retain indentation and blank lines inside HTML `<pre>` blocks. Re-export from the feed to restore formatting in an older corpus.

The URL supplies the same source and example IDs as the online import. Both modes use the same
size and XML limits. Without an HTTP charset, both read the encoding from the XML itself
(UTF-8 by default). If the server specified a charset in its Content-Type header, pass that
value when importing the snapshot, for example `--feed-charset iso-8859-1`. An encoding error
stops either import before it replaces the previous corpus. Choose an output path distinct from the snapshot.

Notes:

- `--output` defaults to `datasets/rss_examples.jsonl` if you omit it.
- `--limit` selects up to 25 distinct usable episodes by default, in feed order. Identical repeats count once.
- RSS episode IDs use the GUID, falling back to the link and then the title. GUIDs and links keep their
  XML-decoded text, including internal whitespace. For example, `A&amp;amp;B` and `A&amp;B` identify
  different episodes. Rebuild and replace an older corpus if a previous import collapsed internal whitespace
  or interpreted part of a GUID or link as an HTML entity. This includes query strings such as
  `?a=1&amp;copy=2`, which older imports read as `?a=1©=2`. The ID for `A&amp;B` stays the same.
- `--timeout-seconds` sets the whole-transfer deadline (default 20 seconds).
- RSS XML is capped at 8 MiB, 100,000 elements, 64 levels and 4 MiB of UTF-8 text/attribute values.
  DTD/entity declarations are refused. Parsing retains only one requested item subtree at a time;
  it validates the remaining document within the same work limits. Refusals preserve the old export.
- Atom link resolution has its own 8 MiB budget: every `xml:base` or `href` resolution charges
  the UTF-8 bytes of its base and reference, including repeated entries and links that turn out
  unusable. Exceeding it fails the import and preserves the old export.
- The original source URL is used only for transport. JSONL and CLI diagnostics omit userinfo,
  query and fragment; re-export old corpora to remove previously stored source credentials.
  Episode text is not scanned for secrets.
- If records with the same example ID disagree before the selection reaches its limit, the import
  stops before replacing an existing file. The error shows the hashed example ID.
- The JSONL `output` field contains normalized episode description HTML.
- The exporter adds each RSS item category or Atom entry category term to that episode's `keywords`.
  Re-export an existing corpus to use its categories for topic matching. If the serialized data exceeds
  the reader limits (256 KiB per line, 8 MiB total, 10,000 lines), the existing file is preserved.
  Point `tags.examples` at the file to show past episodes' keywords to the tag-asset prompts.

## Wagtail/CMS API examples

```bash
podcast cms-examples \
  --api-url 'https://example.com/api/v2/pages/?type=podcast.EpisodePage' \
  --output datasets/cms_examples.jsonl \
  --limit 25
```

Notes:

- The command skips items that do not have a title plus description or shownotes HTML.
- Request URLs retain credentials and filters only for transport. Exported `api_url` and the CLI
  source diagnostic omit URL userinfo, query strings and fragments; canonical API sources also
  drop trailing slashes. The public `link` omits userinfo, the fragment and credential-like query
  parameters (any name containing a credential stem such as token, secret, password, apikey,
  privatekey, signature, sessionid, credential, jwt or oauth, or with a name part `key`, `sig`,
  `auth`, `sid`, `pass` or `session`) but keeps ordinary ones such as `?p=123` or `?author=5`, which can be the only episode identity; an
  unparseable link is exported as `null`. IDs remain stable. Re-export old datasets
  to remove credentials previously stored in URL provenance. Episode text is not a secret scanner:
  only export editorial content intended for few-shot prompts.
- Field names support dot-notation for nested payloads (for example, `meta.html_url`).
- The CLI preserves filters in `--api-url` and sets the `limit` query param to `--limit`
  (default `25`), replacing any existing `limit` values in the URL. Repeated filters are preserved.
  With Wagtail's nonnegative integer `meta.total_count`, the CLI reads further pages until it
  has enough distinct usable episodes. The first occurrence of each example ID determines its
  position. Identical normalized examples count once. Conflicting records encountered for the
  same ID stop the import and preserve the previous export. This also applies when the public
  link or title supplies the identity for an episode without a page ID. Each offset advances by
  the number of raw items received, even when the server caps the page size. After a redirect, pagination continues at the URL that
  served the page, keeping its filters and page size. Host-only cookies stay on their original host. Domain cookies
  can accompany redirects between matching fully qualified hosts.
  An explicit starting offset is respected, using the last value if repeated.
  Reaching the reported total, an empty page or a repeated page exports the usable episodes
  found so far in source order. If none qualify, the command fails and keeps the previous file.
  A bare list or a response without a valid total is read as one page.
- The fetch allows up to 100 pages and 8 MiB of response bodies combined, independent of
  `--limit`. Exceeding either budget fails the export and preserves the previous file.
  JSON decoding follows the bounded read. Duplicate members at any object level and nesting
  beyond 64 containers are refused before selecting episodes. Decoder recursion/resource errors
  use the same content-free invalid-JSON diagnostic and preserve the previous export.
- `--timeout-seconds` (default 20, finite and above 0) is a per-operation timeout: it applies
  to each connection attempt, each read and each write separately. It is not a deadline
  for the whole request. A server that keeps sending slowly is stopped by the body limit,
  not by a wall-clock limit, so such an export can take much longer than the timeout;
  interrupt it by hand if needed.
- At most 5 redirects per page are followed, and redirect bodies are never read, so they cannot
  bypass the body limit.
- The request asks for uncompressed JSON (`Accept-Encoding: identity`); unsolicited
  compressed responses are rejected to prevent unbounded decompression.
- HTTP errors stop before reading the body. Oversized, timed-out, invalid JSON and
  network failures report a bounded diagnostic and leave an existing export untouched.

If your Wagtail API returns metadata in `meta`, supply the field mapping explicitly:

```bash
podcast cms-examples \
  --api-url 'https://example.com/api/v2/pages/?type=podcast.EpisodePage' \
  --link-field meta.html_url \
  --slug-field meta.slug \
  --published-field meta.first_published_at \
  --page-id-field meta.id
```

The CMS command supports these field options:

- `--title-field`
- `--summary-field`
- `--description-field`
- `--shownotes-field`
- `--tags-field`
- `--link-field`
- `--slug-field`
- `--published-field`
- `--page-id-field`

## Check the output

Run `podcast check-examples examples.jsonl` after editing a corpus and before drafting.
It uses the draft loader locally and requires only the dataset file. For example, save these
three lines as `examples.jsonl` (the middle line is blank):

```jsonl
{"id":"intro","input":"Topic A","output":"Opening A"}

{"id":"intro","input":"Topic B","output":"Opening B"}
```

The command prints `Valid records: 2; unique example IDs: 1` and exits successfully.
Blank lines are skipped, repeated IDs are allowed, and records without an ID use the loader's
generated ID. If you remove the closing brace from the last line, the command exits with
status 1 and prints `Error: Invalid JSONL record at line 3 (JSON/record admission).` to
standard error. Record diagnostics omit example text.

See `reference/few-shot-dataset-jsonl.md` for the full field list.

## Output preservation

Both `podcast rss-examples` and `podcast cms-examples` serialize the complete dataset
before writing a unique temporary file beside the requested output. A corpus can contain
up to 10,000 output records and 8 MiB in total, with at most 256 KiB per JSONL line.
These byte limits include JSON escapes, UTF-8 multibyte characters and the final newline
of each record. If a record exceeds a limit, the command reports its one-based output
position and the limit, and preserves any existing file. They flush and
sync that file before atomically replacing the output. Serialization, temporary-file
write, or replacement failures preserve an existing corpus unchanged and remove the
temporary file. Successful exports use UTF-8, sorted JSON keys, and one newline per
record; an empty dataset produces an empty file.

Existing output permission bits are preserved. New exports are owner-only (0600),
matching workspace atomic writes; use `chmod` to grant access when sharing a corpus.
Replacement creates a file owned by the exporting user. An output path that is a
symlink is replaced with a regular file; the symlink target is not modified.
