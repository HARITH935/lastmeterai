# LastMeter AI — Frontend

React 19, TypeScript and Vite. See the [main README](../README.md) for what the project does.

```bash
cp .env.example .env.local   # set VITE_MAPBOX_TOKEN and VITE_API_BASE=http://localhost:5001
npm install
npm run dev                  # http://localhost:5173
```

| Folder | Contents |
|---|---|
| `src/pages/` | One file per screen |
| `src/api/` | One client per backend area |
| `src/components/` | Shared layout and UI pieces |
| `src/contexts/` | Login, live updates, theme and toasts |
| `src/router/` | Routes and navigation links |

`npm run build` creates the production build and `npm run lint` checks the code.
