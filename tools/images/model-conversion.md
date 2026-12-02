# Manual evaluation model conversion

The **Convert evaluation models** GitHub Actions workflow prepares the experimental ONNX checkpoints used by PR #667 (Refs #657). It is manual-only; pushes, pull requests and schedules do not trigger it. It does not install DTFlow or run its test suite.

After the workflow is merged into the default branch, open [Actions](https://github.com/djebaz/dtflow/actions), choose **Convert evaluation models**, select **Run workflow**, and choose **both**, **smolvlm-base**, or **openvision-small**. Use the default branch, or a branch containing the same workflow and preparation scripts. Each selected model runs in its own CPU-only Ubuntu job with a 30-minute timeout. A run consumes GitHub Actions minutes and artifact storage; no job is started automatically.

Download the successful job's ZIP artifact from the run summary and extract its files directly into the following repository-relative directory on the inference PC (avoid an extra nested ZIP-name directory):

| Artifact | Extract into |
| --- | --- |
| `smolvlm-256m-base-onnx` | `tmp/smolvlm_poc/models/base/` |
| `openvision-small-int8-onnx` | `tmp/evaluation_poc/models/openvision-vit-small16-int8/` |

The artifacts contain prepared ONNX files, tokenizer/configuration where required, and the matching manifest; no source weights or private images are included. Keep the manifest together with its files. Artifacts expire after seven days. The two jobs are independent, so a failed conversion does not prevent the other job from publishing its successful output. See the run logs for conversion errors. Do not mix files from different runs.

The inference scripts and experiment guide remain in PR #667. These exports are experimental: a successful conversion does not establish numerical parity, semantic quality or compatibility on the legacy Windows CPU. Neither conversion has yet been executed by the development agent.
