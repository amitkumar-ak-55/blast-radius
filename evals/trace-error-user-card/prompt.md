A developer pasted this browser error from Vite:
```
TypeError: Cannot read properties of undefined (reading 'toLowerCase')
    at formatEmail (http://localhost:5173/src/utils/format.ts?t=123:3:14)
    at UserCard (webpack-internal:///./src/components/UserCard.tsx:10:17)
    at renderWithHooks (http://localhost:5173/node_modules/react-dom/cjs/react-dom.development.js:120:5)
```
Use BlastRadius `trace_error` to identify the in-repo enclosing definitions, their direct callers, and affected test files before editing.
