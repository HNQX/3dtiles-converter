# Bundled Meshoptimizer 1.3.0

`encoder.wasm` and `decoder.wasm` are the original WebAssembly modules unpacked
from the official `meshoptimizer@1.3.0` npm distribution, respectively
`meshopt_encoder.js` (`wasm`) and `meshopt_decoder.mjs` (`wasm_base`). No Node.js
or network access is needed at runtime. Python runs these with Wasmtime. The
included MIT license covers both modules. The non-SIMD decoder is used by tests.

- https://www.npmjs.com/package/meshoptimizer/v/1.3.0
- https://github.com/zeux/meshoptimizer/tree/v1.3
