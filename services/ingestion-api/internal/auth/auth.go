// Package auth provides Keycloak JWT authentication and tenant enforcement
// for the /api/v1 routes.
package auth

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"net/http"
	"strings"
	"sync"
	"time"

	"github.com/MicahParks/keyfunc/v2"
	"github.com/gin-gonic/gin"
	"github.com/golang-jwt/jwt/v5"
	"github.com/google/uuid"
	"github.com/jackc/pgx/v5/pgxpool"
)

const tenantClaimPrefix = "tenant-"

type tenantCacheEntry struct {
	id        uuid.UUID
	expiresAt time.Time
}

// Middleware validates Keycloak-issued JWTs and enforces tenant isolation.
type Middleware struct {
	enabled bool
	jwks    *keyfunc.JWKS
	pool    *pgxpool.Pool

	mu          sync.Mutex
	tenantCache map[string]tenantCacheEntry // tenants.name -> id (60s TTL)
}

// New builds the middleware. keycloakURL is the realm base URL, e.g.
// http://keycloak:8080/realms/acmecorp. When enabled is false no JWKS is
// fetched and every request is passed through unchanged.
func New(pool *pgxpool.Pool, keycloakURL string, enabled bool) (*Middleware, error) {
	m := &Middleware{
		enabled:     enabled,
		pool:        pool,
		tenantCache: map[string]tenantCacheEntry{},
	}
	if !enabled {
		log.Println("auth: AUTH_ENABLED=false, all requests pass through unauthenticated")
		return m, nil
	}
	if keycloakURL == "" {
		return nil, errors.New("auth: KEYCLOAK_URL is required when AUTH_ENABLED=true")
	}
	jwksURL := strings.TrimSuffix(keycloakURL, "/") + "/protocol/openid-connect/certs"

	// Keycloak may still be booting; retry the initial JWKS fetch. Afterwards
	// keyfunc refreshes the keys in the background.
	var jwks *keyfunc.JWKS
	var err error
	for attempt := 1; attempt <= 15; attempt++ {
		jwks, err = keyfunc.Get(jwksURL, keyfunc.Options{
			RefreshInterval: 10 * time.Minute,
			RefreshErrorHandler: func(err error) {
				log.Printf("auth: JWKS refresh failed: %v", err)
			},
		})
		if err == nil {
			break
		}
		log.Printf("auth: JWKS fetch attempt %d/15 failed: %v", attempt, err)
		time.Sleep(2 * time.Second)
	}
	if err != nil {
		return nil, fmt.Errorf("auth: fetch JWKS from %s: %w", jwksURL, err)
	}
	log.Printf("auth: JWKS loaded from %s", jwksURL)
	m.jwks = jwks
	return m, nil
}

// Handler returns the gin middleware guarding /api/v1.
func (m *Middleware) Handler() gin.HandlerFunc {
	return func(c *gin.Context) {
		if !m.enabled {
			c.Set("auth_username", "anonymous")
			c.Next()
			return
		}

		header := c.GetHeader("Authorization")
		if !strings.HasPrefix(header, "Bearer ") {
			c.AbortWithStatusJSON(http.StatusUnauthorized, gin.H{"error": "missing or malformed Authorization header"})
			return
		}
		tokenString := strings.TrimSpace(strings.TrimPrefix(header, "Bearer "))

		claims := jwt.MapClaims{}
		// RS256 signature and exp are validated. iss is deliberately NOT
		// enforced: Keycloak derives the issuer from the request hostname, so
		// tokens issued via localhost:6010, keycloak:8080 or Traefik carry
		// different iss values for the same realm.
		token, err := jwt.ParseWithClaims(tokenString, claims, m.jwks.Keyfunc,
			jwt.WithValidMethods([]string{"RS256"}),
			jwt.WithExpirationRequired(),
		)
		if err != nil || !token.Valid {
			c.AbortWithStatusJSON(http.StatusUnauthorized, gin.H{"error": "invalid or expired token"})
			return
		}

		roles := extractRoles(claims)
		platformAdmin := roles["rag-platform-admin"]

		// Method-level role enforcement:
		//   GET                -> rag-admin / rag-editor / rag-viewer (or platform admin)
		//   POST / PUT / DELETE -> rag-admin only (or platform admin)
		if c.Request.Method == http.MethodGet {
			if !platformAdmin && !roles["rag-admin"] && !roles["rag-editor"] && !roles["rag-viewer"] {
				c.AbortWithStatusJSON(http.StatusForbidden, gin.H{"error": "insufficient role: read requires rag-admin, rag-editor or rag-viewer"})
				return
			}
		} else {
			if !platformAdmin && !roles["rag-admin"] {
				c.AbortWithStatusJSON(http.StatusForbidden, gin.H{"error": "insufficient role: write requires rag-admin"})
				return
			}
		}

		// Tenant resolution. Platform admins are cross-tenant and skip tenant
		// matching entirely.
		var tenantID uuid.UUID
		if !platformAdmin {
			claim, _ := claims["tenant_id"].(string)
			if claim == "" {
				c.AbortWithStatusJSON(http.StatusForbidden, gin.H{"error": "token has no tenant_id claim"})
				return
			}
			name := strings.TrimPrefix(claim, tenantClaimPrefix)
			id, err := m.resolveTenant(c.Request.Context(), name)
			if err != nil {
				c.AbortWithStatusJSON(http.StatusForbidden, gin.H{"error": "unknown tenant: " + name})
				return
			}
			tenantID = id

			// The request's tenant_id (query param for GET, JSON body field
			// otherwise) must match the token's tenant. Endpoints without a
			// tenant_id in the request (e.g. path-parameter deletes) skip the
			// match.
			reqTenant := ""
			if c.Request.Method == http.MethodGet {
				reqTenant = c.Query("tenant_id")
			} else {
				reqTenant = bodyTenantID(c)
			}
			if reqTenant != "" {
				reqUUID, err := uuid.Parse(reqTenant)
				if err != nil || reqUUID != tenantID {
					c.AbortWithStatusJSON(http.StatusForbidden, gin.H{"error": "tenant_id does not match token tenant"})
					return
				}
			}
		}

		c.Set("auth_tenant_id", tenantID.String())
		c.Set("auth_roles", roles)
		c.Set("auth_username", extractUsername(claims))
		c.Next()
	}
}

// extractUsername picks a human-readable caller identity from the token:
// preferred_username, falling back to the subject, then "unknown".
func extractUsername(claims jwt.MapClaims) string {
	if v, _ := claims["preferred_username"].(string); v != "" {
		return v
	}
	if v, _ := claims["sub"].(string); v != "" {
		return v
	}
	return "unknown"
}

// extractRoles reads realm roles from the realm_access.roles claim.
func extractRoles(claims jwt.MapClaims) map[string]bool {
	roles := map[string]bool{}
	realmAccess, ok := claims["realm_access"].(map[string]any)
	if !ok {
		return roles
	}
	list, ok := realmAccess["roles"].([]any)
	if !ok {
		return roles
	}
	for _, r := range list {
		if s, ok := r.(string); ok {
			roles[s] = true
		}
	}
	return roles
}

// bodyTenantID reads the request body, extracts {"tenant_id": "..."} and
// restores the body so downstream handlers can read it again.
func bodyTenantID(c *gin.Context) string {
	if c.Request.Body == nil {
		return ""
	}
	body, err := io.ReadAll(c.Request.Body)
	if err != nil {
		return ""
	}
	c.Request.Body = io.NopCloser(bytes.NewBuffer(body))
	var parsed struct {
		TenantID string `json:"tenant_id"`
	}
	if err := json.Unmarshal(body, &parsed); err != nil {
		return ""
	}
	return parsed.TenantID
}

// resolveTenant maps a tenants.name to its UUID, cached for 60 seconds.
func (m *Middleware) resolveTenant(ctx context.Context, name string) (uuid.UUID, error) {
	m.mu.Lock()
	if entry, ok := m.tenantCache[name]; ok && time.Now().Before(entry.expiresAt) {
		m.mu.Unlock()
		return entry.id, nil
	}
	m.mu.Unlock()

	var id uuid.UUID
	err := m.pool.QueryRow(ctx, "SELECT id FROM tenants WHERE name = $1", name).Scan(&id)
	if err != nil {
		return uuid.Nil, err
	}

	m.mu.Lock()
	m.tenantCache[name] = tenantCacheEntry{id: id, expiresAt: time.Now().Add(60 * time.Second)}
	m.mu.Unlock()
	return id, nil
}
