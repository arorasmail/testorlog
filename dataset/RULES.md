# Journey Controller routing rule (node 3)

The spec (Section 2, node 3) says routing is "based on MCP + score" but leaves the
exact rule to the implementer, since it's harness-agnostic. This PoC uses one fixed,
documented rule so all candidates route identically:

- MCP reasons include `CIBIL_SHORTFALL` → **not_doable** (terminal, node 3a). A bureau
  score isn't curable by an AMB/vintage nudge.
- MCP reasons include `AMB_AMC_SHORTFALL` and/or `VINTAGE_INSUFFICIENT`, and no
  `CIBIL_SHORTFALL` → **doable_curable** (node 3b nudge loop; re-enters node 2 after
  each nudge).
- No MCP reasons (`mcp_result: pass`) → **doable_clean**, continues to node 4.

# Simulating a "cure" in the 3b loop

Real AMB/vintage cures happen because the customer acts after a nudge. Since there's no
real core banking system behind this PoC, each `doable_curable` case carries a `cure`
block naming the nudge stage after which its underlying fields flip to passing values.
The node-2 re-evaluation tool call after that nudge stage should use the cured values
(the case driver script swaps them in `mocks/admin/seed` / task input before that
re-entry), which lets the case fall through to `doable_clean` and continue.
