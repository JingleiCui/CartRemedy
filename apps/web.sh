#!/usr/bin/env bash
set -euo pipefail
root="$(cd "$(dirname "$0")/.." && pwd)"
cd "$root"
checkout=.cache/upstream/commerce
workspace=.cache/web
if [[ "${1:-}" == "start-storefront" || "${1:-}" == "start-merchant" ]]; then
    surface="${1#start-}"
    port=20831
    [[ "$surface" == merchant ]] && port=20832
    cd "$workspace/examples/retail/$surface-web"
    export NEXT_TELEMETRY_DISABLED=1
    exec ../../node_modules/.bin/next start -H 127.0.0.1 -p "$port"
fi
if [[ ! -d "$checkout/.git" ]]; then
    printf 'Prepare the pinned Retail checkout with bash probes/retail.sh\n' >&2
    exit 2
fi
if [[ ! -d "$workspace/examples" ]]; then
    mkdir -p "$workspace"
    git -C "$checkout" archive HEAD examples | tar -xf - -C "$workspace"
fi
for surface in storefront merchant; do
    app="$workspace/examples/retail/$surface-web/app"
    cp "apps/overlay/$surface.tsx" "$app/page.tsx"
    cp apps/overlay/workspace.tsx "$app/cartremedy.tsx"
    # Generate from upstream originals. Avoid font downloads during runtime and build.
    git -C "$checkout" show "HEAD:examples/retail/$surface-web/app/layout.tsx" | awk '
        /import .*next\/font/ {next}
        /const instrumentSans =/ {skip=1}
        skip && /^\}\);/ {skip=0; next}
        !skip {gsub(/ className=\{instrumentSans.variable\}/,""); print}
    ' > "$app/layout.tsx"
    git -C "$checkout" show "HEAD:examples/retail/$surface-web/app/globals.css" > "$app/globals.css"
    cat apps/overlay/globals.css >> "$app/globals.css"
done
cd "$workspace/examples"
if [[ ! -x node_modules/.bin/next ]]; then
    npm ci --no-audit --no-fund
fi
export NEXT_TELEMETRY_DISABLED=1
case "${1:-}" in
    build)
        npm run build --workspace acme-retail-storefront-web
        npm run build --workspace acme-retail-merchant-web
        ;;
    storefront)
        cd retail/storefront-web
        exec ../../node_modules/.bin/next dev -H 127.0.0.1 -p 20831
        ;;
    merchant)
        cd retail/merchant-web
        exec ../../node_modules/.bin/next dev -H 127.0.0.1 -p 20832
        ;;
    *) printf 'Usage: apps/web.sh storefront|merchant|build|start-storefront|start-merchant\n' >&2; exit 2 ;;
esac
