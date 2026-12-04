# A4P ArkTS SDK Quick Start

> Goal: build the `a4p` HAR library and the on-device test HAP from the command line, and learn how to run the hypium suites in DevEco Studio or on a device.
>
> 中文: [quick-start_zh.md](quick-start_zh.md)

## 1. Prerequisites

| Dependency | Requirement |
| --- | --- |
| DevEco Studio | ≥ 5.0 with HarmonyOS SDK API 12 (`5.0.0(12)`) |
| ohpm / hvigorw | required for CLI builds (on PATH, or passed via `--ohpm` / `--hvigorw`) |
| Bash | required by the build script (Git Bash works on Windows) |
| java | required to package the on-device test HAP (DevEco Studio's bundled JBR works) |

Notes: this SDK is the HarmonyOS implementation of the A4P payment-intent protocol (HAR module name `a4p`, wire-format version `1.0`). It shares the L1/L2/L3 signature chain, canonical JSON rules, error-code table, and wire field names with the Java SDK. The SDK itself has no third-party runtime dependencies.

## 2. Build the HAR and test HAP

```bash
cd A4P-arkts-sdk
bash scripts/build.sh
```

The script runs: `ohpm install --all` → `hvigorw clean` → `hvigorw assembleHar` (release) → `hvigorw genOnDeviceTestHap` (test mode).

Artifacts:

| Artifact | Path |
| --- | --- |
| HAR library | `a4p/build/default/outputs/default/a4p.har` |
| On-device test HAP (unsigned) | `a4p/build/default/outputs/ohosTest/a4p-ohosTest-unsigned.hap` |

If `ohpm` / `hvigorw` are not on PATH:

```bash
bash scripts/build.sh --ohpm <path-to-ohpm> --hvigorw <path-to-hvigorw>
```

## 3. Run the tests

- **DevEco Studio**: open the project and run the tests for `a4p/src/ohosTest`.
- **Device / emulator**: the HAP must be signed before installation — the step 2 CLI artifact is unsigned; configure automatic signing in DevEco Studio (File > Project Structure > Signing Configs) and let the IDE sign, install, and run it.

The on-device suites contain 300+ cases covering the lifecycle (create / issue / sign / activate / verify / revoke), execution accounting, quota caps and rollback, order idempotency, cart template matching, and codec round trips (`A4p.test.ets`, `A4pCodec.test.ets`, `Utils.test.ets`, and others). Local unit tests live in `a4p/src/test` (they need the SDK Previewer).

There is no example app: **the test sources double as reference usage** (mocks live in `a4p/src/ohosTest/`; they are deterministic test doubles and must not be used for real authorization).

## 4. Signing and verification integration

The SDK bundles no signature implementation; signing and verification are injected entirely by the application through interfaces:

```typescript
// Interfaces defined by the SDK; implementations provided by the application
export interface Signer {
  sign(data: Uint8Array): SignatureInfo;
}
export interface SignatureVerifier {
  verify(data: Uint8Array, sig: SignatureInfo): VerificationResult;
}
```

Notes on the signature algorithm:

- The protocol's signature algorithm is `RSA3072`; the implementation vehicle is the application's choice, and the SDK uses and depends on no crypto component.
- The repository ships no ArkTS-side `RSA3072` reference implementation: the on-device tests use a deterministic `MockSigner` (an XOR test double, unfit for real authorization); the reference implementation is the Java-side example [Rsa3072.java](../../A4P-java-sdk/examples/src/main/java/io/openjiuwen/a4p/examples/Rsa3072.java).
- Interoperability is guaranteed by **following the same rules** (canonical JSON and signature rules), independent of the underlying crypto library: any two implementations of `RSA3072` interoperate, including with the Java SDK's `Rsa3072` adapter.

## 5. (Optional) Docker toolchain

```bash
docker buildx build -f docker/Dockerfile --load -t a4p-arkts-builder .
docker run --rm -v "$PWD:/workspace" a4p-arkts-builder bash scripts/build.sh
```

The image bundles JDK 17 and the HarmonyOS Command Line Tools (Linux x86_64); see [docker/README.md](../docker/README.md).

## Known boundaries

- The execution ledger is in memory and per-context: durability, locked persistence, replay prevention, and key-to-identity binding belong to the intent center (the application).
- Context operations are unsynchronized and safe only in the single-threaded ArkTS runtime (the Java SDK's context methods are `synchronized`, but both cover a single object only).
- All lifecycle / execution functions require an explicit `now` (epoch milliseconds); the SDK applies no clock-skew tolerance, so production code must derive `now` from a trusted clock.

## Further reading

- SDK guide: [A4P-arkts-sdk/README.md](../README.md)
- Canonical JSON and signed-bytes rules (the shared source of truth): [A4P-java-sdk/docs/serialization_and_signature_rules.md](../../A4P-java-sdk/docs/serialization_and_signature_rules.md)
- The Java-side implementation: [A4P Java Quick Start](../../A4P-java-sdk/docs/quick-start.md)

---

## Navigation

- [Documentation home](../../docs/README_EN.md)
- [Build and test](../../docs/en/how-to/build-and-test.md)
- [Architecture](../../docs/en/explanation/architecture.md)
