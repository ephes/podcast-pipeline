# Few-shot dataset JSONL

`podcast rss-examples` and `podcast cms-examples` write JSONL files where each line is a JSON object. The format uses
`version: 1` for the current schema.

## Shared fields

- `version` (int): schema version, currently `1`.
- `source` (string): `rss` or `cms`.
- `example_id` (string): stable id prefixed by the source, for example `rss_<hash>` or `cms_<hash>`.
- `input` (string): prompt input text containing `Title: ...` and optional `Summary: ...`.
- `output` (string): normalized HTML used for few-shot prompting.
- `title` (string): episode title.
- `summary` (string or null): episode summary.
- `link` (string or null): public episode URL. Atom imports resolve relative alternate links using the document URL and inherited `xml:base`. An unsupported or malformed target yields `null`.
- `published` (string or null): publication timestamp as provided by the source. Atom entries fall back to their last update time when the publication time is absent.

## RSS-only fields

- `guid` (string or null): RSS GUID or Atom entry ID. For the same feed source, entries with an Atom ID keep their existing `example_id` on re-import.
  Without an Atom ID, the resolved link supplies the identity, with the title as fallback. An unchanged absolute
  link keeps its ID. Rebuild older corpora containing ID-less relative or unusable links as a whole, since those
  examples can receive new IDs.
- `feed_url` (string): canonical RSS source without userinfo, query or fragment (HTTPX host/default-port normalization).
- `keywords` (list of strings): RSS keywords in their original order, followed by direct item categories in feed order.
  Atom entries use the `term` attribute of each direct Atom `category`. Each category is one value, including any
  spaces or commas. Empty values are skipped and the first occurrence of each distinct string is kept.
  Tag-asset few-shot prompts render each tag on one line. The comma-separated iTunes prompt omits
  terms the tag parser would split or reinterpret, such as `Art, Design`, `CI | CD` or `-O2`. The original terms remain available for topic matching.

## CMS-only fields

- `description_html` (string or null): normalized HTML from the CMS description field.
- `shownotes_html` (string or null): normalized HTML from the CMS shownotes field.
- `tags` (list of strings): tags or categories for the episode.
- `slug` (string or null): page slug.
- `page_id` (string or null): CMS page id.
- `api_url` (string): canonical API source, without credentials, query, fragment or trailing slashes.
  CMS `link` provenance omits userinfo, fragment and credential-like query parameters, keeps
  ordinary query parameters, and is `null` when the link cannot be parsed. The complete request URL
  is used only by transport, never exported or printed. Existing datasets need re-exporting to
  remove previously stored URL secrets.

## Example record

```json
{"api_url":"https://example.com/api/v2/pages","description_html":null,"example_id":"cms_ab12cd34ef56","input":"Title: Episode Title\nSummary: Short summary.","link":"https://example.com/episodes/episode-title/","output":"<p>Show notes</p>","page_id":"123","published":"2024-05-01T10:00:00Z","shownotes_html":"<p>Show notes</p>","slug":"episode-title","source":"cms","summary":"Short summary.","tags":["automation","podcasting"],"title":"Episode Title","version":1}
```

## Selection identity and matching

Examples are unique by a non-blank string `example_id`/`id` (compared exactly, including whitespace),
or by the generated input/output hash. A truthy `example_id` takes precedence over `id`;
if that chosen value is not a non-blank string, the input/output hash is used.
The generated ID hashes a UTF-8 JSON array containing the two strings in order. This preserves
the field boundary even when either string contains newlines. Identical pairs get the same ID.
Older runs hashed the strings joined by a newline, so `podcast check-examples` can now report
more distinct IDs for the same corpus. Previously saved prompt payloads contain the selected
input and output text and remain readable without recalculating any IDs.

With empty or blank topics, the first record for each id wins in dataset order; later unique
records fill the limit. With topics, each ID contributes its highest positive score. Ties use
dataset order, including ties between records for the same ID. Ranking selects up to the requested
limit from these matches. If fewer unique IDs match, a scan in dataset order fills remaining slots
with IDs that have yet to be selected.
Matching uses Unicode words (underscores separate words), casefolding and NFC normalization,
so Latin accented words with precomposable characters and decomposed umlauts match consistently
without single-letter fragments. Combining marks that NFC cannot compose remain word separators.

## CMS identifier migration

CMS identifiers hash the canonical API source plus page ID. The exporter accepts
integers and strings that are nonblank after trimming. A missing or unsupported page ID
falls back to the public link, then the title. The source uses HTTPX URL normalization (including host case and default
ports), removes credentials, query parameters and fragments, and strips trailing
path slashes. Different API paths or origins identify different sources; filters and
requested counts do not change IDs. Repeat exports from one source keep stable IDs.

This replaces the previous page-only digest. Regenerate existing CMS JSONL exports
with `podcast cms-examples` and replace the old files rather than combining old and
new identifiers. Record schema version remains 1.

## RSS identifier migration

RSS IDs hash a JSON pair of canonical credential-free feed source and episode GUID (falling back
to link, then title). Host case/default ports are normalized; userinfo, query and fragment do not
change identity. Different source origins or paths remain distinct, including feeds with local
GUIDs such as `episode-1`. Repeat exports from a canonical source keep stable IDs.
Within one export, only the first copy of an identical record is written, and repeats do not count
toward `--limit`. If records with the same ID differ in any field before the export has selected
`--limit` distinct episodes, the exporter reports the hashed ID and leaves the prior corpus in place.
Items after that point are skipped for selection and conflict checks, so a later conflicting copy
does not stop the export; the whole document is still parsed and held to the XML limits.

Regenerate existing RSS corpora with `podcast rss-examples` and replace old files rather than
combining old and new identifiers. Record schema version remains 1. Sources distinguished only by
query parameters intentionally share this credential-free provenance identity.

## Local corpus admission

Configured `tags.examples` is opened once, nonblocking and without following symlinks, and must
be a regular UTF-8 file. Limits are 8 MiB total, 256 KiB per physical line (including its newline)
and 10,000 physical lines (including blank lines). Actual reads enforce the byte limits even when
the file grows. Size, modification/change times and descriptor identity must stay unchanged during
reading. All file admission finishes before JSON construction; failures leave the runner unstarted.

Each nonblank line must be one object. Duplicate members at every level, NaN/Infinity, overflowing
floats, integers over 4,300 encoded characters, and nesting beyond 64 containers are refused.
Decoder recursion/numeric and record-shape failures become `TagConfigError` with a bounded line
number/category diagnostic. Each record must have a complete pair of strings, either `input`/`output`
or the legacy `user`/`assistant`. When any field from both pairs is present, both pairs must be
complete and the corresponding strings must match exactly, including whitespace. Incomplete or
conflicting pairs are reported by line number and field names. Diagnostics omit example text.
Split oversized corpora explicitly; selection does not silently truncate a refused corpus.
