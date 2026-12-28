# Review-round override: who gives the exception?

For the general design across controls, see [Operator overrides in general](analysis_overrides_general_2026-12-28.md).

**Claim check.** Design claims were read in the cited files and headings; checker claims in `review_rounds.py`, `operator_override`. The reported practice of renewing comments after each block is **unchecked** here.

Today the checker can lift a three-round cap for one PR using `/override-round-cap` on the first line and a reason of at least 20 characters. [`operator_override`](../../execution/daemons/apis/review_rounds.py).

## 1. Approval and reserved authority

The design's approval is an explicit yes, no, or veto by a required principal on a checkpoint. The record identifies the awaited and resolving principals; silence grants nothing. An `operator_only` resolution records a decision, not its effect. A signature authenticates a delivery but does not, by itself, resolve its actor to a principal. [Authority model, “Approval” and “Identity is answered here”](../foundation/authority_model.md#approval); [Authority model, “Identity is answered here”](../foundation/authority_model.md#identity-is-answered-here-and-it-is-not-a-document-of-its-own).

The instance owner alone holds acts the design reserves to the operator; no grant extends them. Examples include waiving a required verdict, owner-only checkpoint resolution, and minting or widening an externally issued credential. This cap exception is not classified in that table; owner-only is the conservative reading pending a ruling. [Authority model, “The acts the design reserves to the operator are the instance owner's alone”](../foundation/authority_model.md#the-acts-the-design-reserves-to-the-operator-are-the-instance-owners-alone-and-no-grant-extends-them).

## 2. A: an agent posts with a per-use credential

No, a grant does not turn an agent's comment into the operator's decision. The design records delegation as **agent for operator**, with the agent still attributed as actor; delegation is not impersonation. Using the owner's GitHub account would conceal the agent externally. Where the host can issue per-agent credentials, the design requires them. The current checker requires an unedited, PR-local comment by the configured operator login; an agent-authored comment fails. [Authority model, “Principals,” “Delegation”](../foundation/authority_model.md#principals); [Adapters, “Per-agent credentials where the system issues them”](../foundation/adapters.md#per-agent-credentials-where-the-system-issues-them-a-shared-credential-where-it-does-not); [`operator_override`](../../execution/daemons/apis/review_rounds.py).

The September 26 split lets the swarm rotate credentials it both issues and consumes after a live check, but leaves provider key minting with the operator and root secrets wholly with the operator. It does not delegate owner-only decisions. A per-use credential leaves who decided unresolved. [Adapters, “A per-agent credential is an obligation where the system issues one”](../foundation/adapters.md#a-per-agent-credential-is-an-obligation-where-the-system-issues-one); [Authority model, “Grants”](../foundation/authority_model.md#grants).

## 3. B: an operator signature recorded in the record

A trust root here is the binding that lets a verifier connect proof of key possession to the **owner principal** authorized for this exception; a self-declared key or name is insufficient. Trusting a new operator public key introduces that anchor, even in existing records. The signed-write client serves agents; it does not establish operator signing. The `operator_profile` is descriptive and carries no authority edges; the owner principal and credential binding belong in the authority model. [Authority model, “Principals,” “What the credential binding carries”](../foundation/authority_model.md#principals); [Authority model, “Identity is answered here”](../foundation/authority_model.md#identity-is-answered-here-and-it-is-not-a-document-of-its-own); [Signed daemon writes, “What the client does before you touch anything”](../aauth/signed_daemon_writes.md#what-the-client-does-before-you-touch-anything).

B can fit if the owner signs the exact repository, PR, permitted next round, reason, and expiry; the record verifies and binds that evidence to the owner, and the approval tool reads it fresh and refuses missing, malformed, revoked, or unreadable evidence. An existing checkpoint or signed observation could carry it; a parallel store would violate the single-record rule. This is unimplemented. Key enrollment, recovery, replay, and checker changes need full five-lens review; the operator must rule whether signed evidence may replace the comment. [Authority model, “Approval,” “Attribution”](../foundation/authority_model.md#approval); [Charter, “What happened is reconstructable from one record”](../foundation/charter.md#3-what-happened-is-reconstructable-from-one-record-without-a-second-log); [Principles, “Extend the mechanism that already generalizes”](../foundation/principles.md#6-extend-the-mechanism-that-already-generalizes-do-not-build-a-parallel-one); [Failure posture, “The rules”](../foundation/failure_posture.md#the-rules).

## 4. C: owner posts the PR comment

C fits the conservative owner-only reading and preserves the existing verifier: it checks the GitHub author, PR-local URL, unchanged timestamp, command, and reason, then rechecks before approval. Each further round costs a manual comment; travel or unreachability delays repair. An absent decision must hold. [Authority model, “Approval”](../foundation/authority_model.md#approval); [Failure posture, “The rules”](../foundation/failure_posture.md#the-rules); [`operator_override`](../../execution/daemons/apis/review_rounds.py).

## 5. Recommendation and next step

Keep C for now. It preserves visible authorship while the operator judges B's added trust path. Next, rule on the questions below; if B wins, draft its evidence and key-binding contract for five-lens review. A should not proceed by handing an agent the owner's GitHub credential. [Authority model, “Delegation,” “The acts the design reserves to the operator are the instance owner's alone”](../foundation/authority_model.md#delegation); [Adapters, “A per-agent credential is an obligation where the system issues one”](../foundation/adapters.md#a-per-agent-credential-is-an-obligation-where-the-system-issues-one).

## 6. Decisions the design leaves open

- **What is one authorization?** One next review round (recommended; renew after another block), or every later round on that PR (less interruption, broader exception)? The foundation defines checkpoints and grants, not this override's duration. [Authority model, “Approval”](../foundation/authority_model.md#approval).
- **Where should B's operator key be enrolled?** Bind a dedicated public key to the owner principal (recommended), or reuse an existing credential (less setup, wider compromise reach)? The operator must choose the authority root and recovery rule. [Authority model, “Principals,” “Grants”](../foundation/authority_model.md#principals).
- **What if the owner cannot respond?** Hold and split or cut the repair (recommended), or designate another instance owner (grants every reserved act, far beyond this exception)? The design offers no narrow grant for a reserved act. [Authority model, “The acts the design reserves to the operator are the instance owner's alone”](../foundation/authority_model.md#the-acts-the-design-reserves-to-the-operator-are-the-instance-owners-alone-and-no-grant-extends-them).

## Citations

Primary design: `docs/foundation/authority_model.md` (Principals, Grants, Attribution, Delegation, Approval, reserved acts); `adapters.md` (per-agent credentials); `charter.md` (objective 3); `principles.md` (principle 6); `failure_posture.md` (rules). Current behavior: `execution/daemons/apis/review_rounds.py` (`operator_override`). Implementation context: `docs/aauth/signed_daemon_writes.md` (client behavior).
