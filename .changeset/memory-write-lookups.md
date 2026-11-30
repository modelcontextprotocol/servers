---
"@modelcontextprotocol/server-memory": patch
---

The write tools (`create_entities`, `create_relations`, `add_observations`, `delete_entities`, `delete_observations`, `delete_relations`) match requested items against the graph through Set and Map lookups instead of a scan per item, so large graphs and batches write much faster and hold the file lock for less time. Results, their order and every message are unchanged.
