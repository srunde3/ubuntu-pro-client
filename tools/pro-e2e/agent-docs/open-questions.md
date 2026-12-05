# Open questions

Each question keeps the ID its source gave it. When one is answered, move the answer into [decisions.md](decisions.md) or its design, and delete it here.

## Two scenario names collide on shared combos

Two scenarios in the corpus share a name with another scenario in the same feature on the same combos, so behave cannot select one of them alone, and those units are refused (DEC-05):

| Feature | Scenario | Ambiguous units |
| --- | --- | --- |
| `features/_version.feature` | Check pro version | 8 |
| `features/api/fix_plan.feature` | Fix command on an unattached machine | 3 |

The fix is to rename the scenarios in `features/`, which is a change to the test suite rather than to this tool. The check itself stays in the domain (DEC-30).
