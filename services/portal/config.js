// ── Environment auto-detection ───────────────────────────────────────────────
// Detects whether we're on localhost or a cloud domain, computes all service
// URLs accordingly. No per-environment file changes needed.
//
// On localhost:  services are on localhost:PORT
// On cloud:      services are on <subdomain>.<base_domain>

(function() {
  var host = window.location.hostname;
  var isLocal = host === 'localhost' || host === '127.0.0.1';

  if (isLocal) {
    window.RAG = {
      baseDomain: 'localhost',
      isLocal: true,
      copilot:   'http://localhost:6013/copilot',
      portal:    'http://localhost:6013',
      outline:   'http://localhost:6030',
      gitea:     'http://localhost:6031',
      nextcloud: 'http://localhost:6032',
      adminer:   'http://localhost:6024',
      grafana:   'http://localhost:6020',
      qdrantAPI: 'http://localhost:6003',     // direct Qdrant HTTP API
      auth:     'http://localhost:6010',     // Keycloak (direct)
    };
  } else {
    // strip "portal." or "rag." prefix to get base domain
    var base = host.replace(/^(portal\.|rag\.)/, '');
    window.RAG = {
      baseDomain: base,
      isLocal: false,
      copilot:   'https://copilot.' + base,
      portal:    'https://portal.' + base,
      outline:   'https://outline.' + base,
      gitea:     'https://gitea.' + base,
      nextcloud: 'https://nextcloud.' + base,
      adminer:   'https://adminer.' + base,
      grafana:   'https://grafana.' + base,
      qdrantAPI: '/qdrant-api',              // proxied through portal domain
      auth:     'https://auth.' + base,     // Keycloak dedicated subdomain
    };
  }
})();
