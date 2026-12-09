# A4P Java SDK Quick Start

> Goal: build and test the A4P Java SDK, then run `PaymentExample` through the complete payment-intent lifecycle — creation (L1) → issuance (L2) → user authorization (L3) → activation → payment reservation → completion.
>
> 中文: [quick-start_zh.md](quick-start_zh.md)

## 1. Prerequisites

| Dependency | Requirement |
| --- | --- |
| JDK | ≥ 17 |
| Maven | ≥ 3.9 |
| Network | the example pulls the exec plugin from Maven Central on first use |

Version notes: the SDK artifact version is `0.3.0`, and the implemented payment-intent wire format version is `1.0`.

## 2. Build and test

```bash
cd A4P-java-sdk
mvn test
mvn package
```

Script alternatives (Bash required; run inside `A4P-java-sdk`):

```bash
bash scripts/build.sh build   # package (tests skipped)
bash scripts/build.sh ut      # SDK + example tests (JaCoCo coverage report under outputs/)
```

## 3. Run PaymentExample

From the **repository root** (`agent-protocol`):

```bash
mvn -f A4P-java-sdk/pom.xml install
mvn -f A4P-java-sdk/examples/pom.xml compile org.codehaus.mojo:exec-maven-plugin:3.6.3:java "-Dexec.mainClass=io.openjiuwen.a4p.examples.PaymentExample"
```

The example uses three independent RSA-3072 key pairs (agent / intent center / user) and demonstrates:

1. `createIntent`: the agent creates and signs L1;
2. `issueIntent`: the intent center verifies L1, binds identities, and signs L2;
3. `signIntent`: the user verifies L2 and signs L3;
4. `activateIntent`: activation freezes the authorization snapshot;
5. `verifyIntentAuthenticity`: verifies the signature chain's authenticity;
6. `createExecution` / `completeExecution`: payment reservation and completion, printing the remaining amount;
7. A serialization / deserialization round trip of the execution context via `A4pIntentCodec`.

## 4. Expected result

The build reports `BUILD SUCCESS`; the example prints the result of each stage and the remaining amount. The digest signer in the test fixtures is a deterministic test double only and **must not** be used for real authorization.

## 5. Security boundaries (read before use)

- **The execution ledger is in memory**: the SDK does not persist contexts. Applications must provide durability, database locking, replay prevention, and key-to-identity binding; `synchronized` does not coordinate across processes or restored copies.
- **Context JSON is for local persistence only** — never use it as a network message; restoration does not re-verify signatures, so integrity protection is the caller's responsibility.
- **The SDK bundles no signature implementation**: inject it through the `Signer` / `SignatureVerifier` interfaces; the recommended adapter is `Rsa3072`.
- Idempotency keys: `intentId` (one intent, one context) and `orderId` (payment idempotency). After performing the real payment, the application must call `completeExecution` or `cancelExecution`.

## Further reading

- SDK guide: [A4P-java-sdk/README.md](../README.md)
- API reference: [docs/API.md](API.md)
- Canonical JSON and signed-bytes rules (shared with ArkTS): [docs/serialization_and_signature_rules.md](serialization_and_signature_rules.md)
- The HarmonyOS implementation: [A4P ArkTS Quick Start](../../A4P-arkts-sdk/docs/quick-start.md)

---

## Navigation

- [Documentation home](../../docs/README_EN.md)
- [Build and test](../../docs/en/how-to/build-and-test.md)
- [Architecture](../../docs/en/explanation/architecture.md)
