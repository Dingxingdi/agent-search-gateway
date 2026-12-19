# alphaXiv fixture provenance

The [alphaXiv MCP reference](https://www.alphaxiv.org/docs/mcp) describes the tool inputs,
ranked paper lists, metadata and full-text option. It does not specify the exact wording
of every single-line outcome. Treat each verified variant as a whole reply for its own tool.

## Authenticated observations on 2026-12-19

Each tool used one authenticated `tools/call` POST to `/mcp/v1` without a setup
exchange. Successful probes for all three tools used revision 2025-11-25 and returned
one text block over SSE. The examples replace paper identifiers, titles, metadata,
query values and prose with synthetic data. Only the layout and status patterns
come from the service.

| Tool | Fixture and case | What was verified |
| --- | --- | --- |
| `lookup_paper` | `lookup.json` · `verified_ranked` | No-exact-title introduction, numbered handles, wrapped titles and links. |
| `lookup_paper` | `lookup.json` · `verified_exact` | Exact-match introduction and label after the candidate link. |
| `discover_papers` | `discovery.json` · `verified_list` | Numbered headings, query-bearing landing links, inline publication dates and wrapped metadata. |
| `get_paper_content` | `content.json` · `paper` | A full-text request delivered page text beyond the abstract. The fixture prose is invented. |
| `lookup_paper` | `lookup.json` · `no_match` | Complete single-line no-candidates response. |
| `get_paper_content` | `content.json` · `missing_paper` | Complete missing-paper response with `fullText=true` and an unversioned modern arXiv ID. The ID is synthetic. |

An empty `discover_papers` response and a separate no-text response for an existing
paper remain unverified. A one-line paper or a paper quoting a notice can be valid.

## Synthetic coverage

- `lookup.json` cases `ranked`, `reuse`, `rejected` and `success` exercise the documented
  list shape, identity handling and invalid records.
- `discovery.json` cases `success` and `rejected` use synthetic titles, metadata and links.
- `content.json` cases `paper`, `one_line` and `quoted_notice` use invented prose to check
  whitespace preservation and complete-response matching.
- The recorder and transport tests construct their own JSON and SSE envelopes, including
  malformed messages, errors, notifications and multi-block text. They contain no live
  credentials, request bodies or extracted paper text.
