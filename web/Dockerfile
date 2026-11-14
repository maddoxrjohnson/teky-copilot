FROM node:22-alpine AS base
# The plain JavaScript pnpm from npm, not corepack's per-platform binary, which comes from a
# second package npm sometimes can't serve.
RUN npm install --global pnpm@12.14.0
WORKDIR /app

FROM base AS deps
COPY package.json pnpm-lock.yaml pnpm-workspace.yaml ./
RUN --mount=type=cache,target=/root/.local/share/pnpm/store pnpm install --frozen-lockfile

# The extension, zipped for the dashboard's download link; compose.yaml passes its folder as the
# "extension" build context.
FROM base AS copilot
RUN apk add --no-cache zip
WORKDIR /extension
COPY --from=extension package.json pnpm-lock.yaml pnpm-workspace.yaml ./
RUN --mount=type=cache,target=/root/.local/share/pnpm/store pnpm install --frozen-lockfile
COPY --from=extension . .
RUN pnpm build && cd dist && zip -r ../teky-copilot.zip .

FROM base AS build
COPY --from=deps /app/node_modules ./node_modules
COPY . .
# Empty means the API is on the same origin, behind one hostname; compose.yaml passes its own.
ARG NEXT_PUBLIC_API_URL=
ENV NEXT_PUBLIC_API_URL=$NEXT_PUBLIC_API_URL NEXT_TELEMETRY_DISABLED=1
RUN pnpm build

FROM node:22-alpine
WORKDIR /app
ENV NODE_ENV=production NEXT_TELEMETRY_DISABLED=1 PORT=3000 HOSTNAME=0.0.0.0
COPY --from=build --chown=node:node /app/.next/standalone ./
COPY --from=build --chown=node:node /app/.next/static ./.next/static
COPY --from=build --chown=node:node /app/public ./public
COPY --from=copilot --chown=node:node /extension/teky-copilot.zip ./public/teky-copilot.zip
USER node
EXPOSE 3000
CMD ["node", "server.js"]
