# Known Limitations

BlastRadius lists everything statically visible in the repo. It cannot see:

- **Dynamic dispatch:** `getattr(obj, method_name)()` or `globals()[name]()`.
- **String-based lookups:** `unittest.mock.patch("pkg.module.func")`, Django URL configs by string path.
- **Reflection and metaprogramming:** Metaclasses that generate methods, `__getattr__` overrides.
- **Decorators that change signatures:** Decorators that wrap a function and change its parameter list.
- **Monkeypatching:** Runtime replacement of functions or methods.
- **Pytest fixture injection:** Fixtures injected by parameter name, not by import.
- **Cross-package resolution:** Symbols from installed third-party packages outside the repo.

The completeness guarantee is: nothing that is statically visible in the repo's source files is missing from the results. Results tagged `name-match-only` are candidates that share a name with the target symbol but could not be confirmed through import or call resolution.
