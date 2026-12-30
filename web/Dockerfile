# gs-web — build the React SPA, serve it from nginx (+ proxy /api → gs-api): the people's door, TLS with an
# operator's certificate of the fleet (nginx.conf.template).
FROM node:22-alpine@sha256:1314fb30ec37592d5845e5a160d522c0e680972aa534549940b8d73bde88481a AS build
WORKDIR /web
COPY package.json ./
RUN npm install
COPY . .
RUN npm run build

FROM nginx:1.27-alpine@sha256:65645c7bb6a0661892a8b03b89d0743208a18dd2f3f17a54ef4b76fb8e2f2a10
COPY --from=build /web/dist /usr/share/nginx/html
# Templated config — the nginx:alpine entrypoint runs envsubst on
# /etc/nginx/templates/*.template at start, substituting ${GS_API_KEY} (the key the
# door adds on the /api proxy after the caller's certificate is verified). nginx's own
# $host/$uri are left alone (envsubst only replaces vars present in the environment).
COPY nginx.conf.template /etc/nginx/templates/default.conf.template
# One server block per fleet is written from this at the start (10-door-guard.sh), then the entrypoint
# substitutes ${GS_API_KEY} in it like in the template above.
COPY fleet-server.conf.in gs-ask-the-signer.conf gs-ask-the-signer-station.conf gs-ask-the-signer-deed.conf /etc/nginx/
# Runs before nginx: no door on every interface, no door without a fleet's certificate, a block per fleet.
COPY --chmod=0755 10-door-guard.sh /docker-entrypoint.d/10-door-guard.sh
# how often one address may ask at the open place (nginx.conf.template)
ENV GS_PERSON_RATE=30r/m
EXPOSE 8443
