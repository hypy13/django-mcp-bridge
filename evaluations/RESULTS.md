# Shop benchmark results

Run on 21 December 2026 with synthetic records, Python 3.13, Django 6.1 and MCP SDK 2.3. The [reproduction instructions](README.md) distinguish three measurements.

## MCP transport and tool correctness

All ten reference workflows returned the exact expected answer through Streamable HTTP. The suite made 23 tool calls, including one deliberately invalid sort followed by a successful recovery. The reporter could see six orders. A separate MCP Inspector 2.20.0 client discovered 15 tools and independently returned that count. These workflows used predefined sequences of tool calls.

## Model routing

| Model | Useful primary route | Invalid routes | Extra selections | Median latency | Visible output tokens |
| --- | ---: | ---: | ---: | ---: | ---: |
| Qwen2.5 0.5B Instruct Q4_K_M, initial prompt | 5/10 | 5 | 38 | 2,413 ms | 864 |
| Qwen2.5 0.5B Instruct Q4_K_M, revised | 7/10 | 0 | 7 | 603 ms | 120 |
| Qwen3 0.6B Q8_0, revised | 7/10 | 0 | 7 | 1,769 ms | 282 |

The initial model frequently selected most of the catalog. The revision includes examples, caps starting tools and supplies aggregation support for list requests mentioning totals. The score includes that helper. The same ten prompts guided the revision and evaluation. Treat this as a regression sample. Run independent prompts and representative models before extrapolating. CPU timings include contention with other local work and are unsuitable for capacity planning.

Both models missed the low-stock calculation, relationship traversal and recovery from the quantity sort request in the routing test. The actual MCP workflows for those cases passed.

## Model files

The test used Node.js 26.15.0 and node-llama-cpp 3.22.4 on CPU. File checksums matched the upstream model metadata.

- [Qwen2.5 0.5B Instruct](https://huggingface.co/Qwen/Qwen2.5-0.5B-Instruct-GGUF/tree/9217f5db79a29953eb74d5343926648285ec7e67), file `qwen2.5-0.5b-instruct-q4_k_m.gguf`
- [Qwen3 0.6B](https://huggingface.co/Qwen/Qwen3-0.6B-GGUF/tree/23749fefcc72300e3a2ad315e1317431b06b590a), file `Qwen3-0.6B-Q8_0.gguf`

## End-to-end chat with the local JSON bridge

| Model | Exact answers | Turns with a successful tool result | Requested calls | Repeated calls | Failed audited calls | Invalid answer messages | Visible output tokens | Wall time |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Qwen2.5 0.5B | 1/10 | 0/10 | 1 | 0 | 1 | 1 | 314 | 126 s |
| Qwen3 0.6B | 0/10 | 0/10 | 3 | 0 | 2 | 5 | 269 | 202 s |

Neither model recovered from a failed audited call. A requested call can be handled by the chat orchestration layer before reaching the dispatcher. Both runs used the default permissive chat policy. Qwen2.5 matched the requested month on one question without reading the orders. That match provides no evidence of correct data access. Neither model produced a verified answer in this test.

**Do not deploy these model and bridge combinations for administrative decisions.** The local bridge presents tools through JSON instructions. It does not measure the native function-calling behavior of hosted providers. Repeat the tests with the intended production provider, including real tool selection, permission isolation and fallback behavior. For exact reports, prefer direct table results. For report-only chat, consider requiring a successful tool result before displaying prose. The separate regression tests cover rejected replies, suppression of unverified streamed text and successful queries under that policy.

See [the measurements](measurements.json) for per-question counts and effective routes. No credentials, raw provider output or production data are included.
