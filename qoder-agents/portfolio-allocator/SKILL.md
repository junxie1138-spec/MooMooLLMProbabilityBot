---
name: portfolio-allocator
description: RETIRED. Superseded by the portfolio-manager skill, which is now the single in-loop allocation authority (allocate/repair). Do not deploy or dispatch this role.
---

# Portfolio allocator (retired)

This role is retired. The `portfolio_manager` agent is the single allocation
authority and now owns the in-loop review:

- `assess_threshold` and `risk_action` as before;
- `allocate` and `repair` for every gate-passing directional candidate,
  returning `size_action` (`no_trade`, `downsize`, `retain`, `upsize`),
  `target_weight` inside the hard envelope, and a calibrated horizon.

See `../portfolio-manager/SKILL.md` and
`../contracts/portfolio_allocation.schema.json`. The application no longer
dispatches `portfolio_allocator`; enabling both would create competing
allocation authorities, so this role must remain disabled and undeployed.
