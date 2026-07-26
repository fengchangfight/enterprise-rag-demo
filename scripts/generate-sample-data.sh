#!/usr/bin/env bash
# generate-sample-data.sh — Seed sample data for POC demo
set -euo pipefail

echo "=== Generating Sample Data ==="
echo ""

# Configuration
MINIO_ALIAS="myminio"
MINIO_URL="http://localhost:9000"
MINIO_ACCESS_KEY="${MINIO_ROOT_USER:-minioadmin}"
MINIO_SECRET_KEY="${MINIO_ROOT_PASSWORD:-changeme_minio_2024}"
BUCKET="corporate-docs"

# 1. Configure MinIO client
echo "[1/4] Configuring MinIO client..."
docker run --rm --network ragpipeline_ragpipeline-net \
    --entrypoint "" \
    minio/mc:latest \
    sh -c "
        mc alias set $MINIO_ALIAS $MINIO_URL $MINIO_ACCESS_KEY $MINIO_SECRET_KEY &&
        mc mb --ignore-existing $MINIO_ALIAS/$BUCKET
    "
echo "  MinIO bucket '$BUCKET' ready"

# 2. Generate sample documents
echo "[2/4] Generating sample corporate documents..."

SAMPLE_DIR="$(mktemp -d)"
trap "rm -rf $SAMPLE_DIR" EXIT

# Document 1: Data Retention Policy
cat > "$SAMPLE_DIR/data-retention-policy.txt" << 'EOF'
ACME CORPORATION — DATA RETENTION POLICY
Effective Date: January 1, 2026
Version: 3.2

1. PURPOSE
This policy establishes the retention periods for corporate data and documents.

2. SCOPE
Applies to all employees, contractors, and third-party vendors.

3. RETENTION PERIODS
3.1 Financial Records: 7 years per SEC regulations.
3.2 Customer PII: Retained for duration of customer relationship plus 3 years.
3.3 Employee Records: 7 years after termination.
3.4 Tax Documents: 10 years.
3.5 Email Communications: 3 years.
3.6 Contracts and Agreements: 10 years after expiration.
3.7 Marketing Materials: 2 years.

4. DATA DISPOSAL
All data must be securely disposed after retention period expires. Hard copies must be shredded. Electronic data must be wiped using DoD 5220.22-M standards.

5. COMPLIANCE
Non-compliance may result in disciplinary action up to and including termination.
EOF

# Document 2: Revenue Recognition Policy
cat > "$SAMPLE_DIR/revenue-recognition.txt" << 'EOF'
ACME CORPORATION — REVENUE RECOGNITION POLICY
Per ASC 606 / IFRS 15

1. CORE PRINCIPLE
Revenue is recognized when control of promised goods or services is transferred to customers in an amount that reflects the consideration the entity expects to be entitled to.

2. FIVE-STEP MODEL
Step 1: Identify the contract with a customer
Step 2: Identify the performance obligations
Step 3: Determine the transaction price
Step 4: Allocate the transaction price
Step 5: Recognize revenue when performance obligations are satisfied

3. SPECIFIC SCENARIOS
3.1 Software Licenses: Revenue from perpetual licenses recognized at point of delivery. SaaS subscriptions recognized ratably over contract term.
3.2 Professional Services: Recognized as services are performed based on hours incurred.
3.3 Hardware: Recognized upon delivery and acceptance by customer.

4. CONTRACT MODIFICATIONS
Modifications are treated as separate contracts if they add distinct goods/services at their standalone selling price.

R&D expenses for fiscal year 2025: $2.1 billion (12.4% of revenue).
Total employees: 12,500 FTE worldwide as of December 31, 2025.
EOF

# Document 3: GDPR Compliance Policy
cat > "$SAMPLE_DIR/gdpr-compliance.txt" << 'EOF'
ACME CORPORATION — GDPR COMPLIANCE FRAMEWORK

1. DATA PROTECTION OFFICER (DPO)
Name: Sarah Mitchell
Contact: dpo@acmecorp.com
The DPO reports directly to the Chief Legal Officer.

2. LAWFUL BASIS FOR PROCESSING
- Consent (marketing, cookies)
- Contractual necessity (service delivery)
- Legal obligation (tax, employment law)
- Legitimate interest (fraud prevention, network security)

3. DATA SUBJECT RIGHTS
3.1 Right to Access: Respond within 30 days. No fee for first request.
3.2 Right to Erasure: Delete personal data within 30 days unless legal retention requirements apply.
3.3 Right to Portability: Provide data in structured, machine-readable format (JSON/CSV).
3.4 Right to Object: Stop processing for direct marketing immediately.

4. DATA BREACH NOTIFICATION
Notify supervisory authority within 72 hours of breach discovery.
Notify affected data subjects without undue delay if high risk.

5. INTERNATIONAL TRANSFERS
Standard Contractual Clauses (SCCs) used for all non-EU transfers.
Data centers in EU (Frankfurt), US (Virginia), and APAC (Singapore).

6. RECORDS OF PROCESSING
Maintained per Article 30. Reviewed quarterly by DPO.
EOF

# Document 4: Risk Factors
cat > "$SAMPLE_DIR/risk-factors.txt" << 'EOF'
ACME CORPORATION — RISK FACTORS DISCLOSURE

1. FOREIGN CURRENCY RISK
Operations in 40+ countries expose the company to currency fluctuations.
A 10% strengthening of USD could reduce annual revenue by ~$150 million.
Primary exposures: EUR, GBP, JPY, CNY, BRL.
Hedging: Forward contracts covering ~60% of forecasted non-USD revenue for next 12 months.

2. CYBERSECURITY RISK
The company processes sensitive data for 5,000+ enterprise customers.
In 2025, the company experienced 3 attempted ransomware attacks (all mitigated).
Annual cybersecurity budget: $85 million.
Third-party penetration testing conducted quarterly.

3. SUPPLY CHAIN RISK
Key semiconductor components sourced from 3 primary suppliers.
Geopolitical tensions in Taiwan Strait could disrupt supply of advanced chips.
Mitigation: 6-month strategic inventory buffer maintained.

4. REGULATORY RISK
Pending antitrust investigation by European Commission (Case COMP/2026-0034).
New AI regulations (EU AI Act) may impact product development timelines.
Estimated compliance cost for EU AI Act: $12-15 million in first year.

5. INTELLECTUAL PROPERTY RISK
Portfolio: 3,000+ patents, 500+ trademarks.
Patent litigation with competitor TechNova (USDC Delaware, Case 2:25-cv-01234).
Potential damages: $50-200 million if adverse ruling.
EOF

# Document 5: PTO Policy
cat > "$SAMPLE_DIR/pto-policy.txt" << 'EOF'
ACME CORPORATION — PAID TIME OFF POLICY

1. ACCRUAL RATES
Full-time employees accrue PTO per pay period (bi-weekly):
- 0-5 years of service: 4.62 hours/period = 120 hours/year (15 days)
- 5-10 years: 6.15 hours/period = 160 hours/year (20 days)
- 10+ years: 7.69 hours/period = 200 hours/year (25 days)

2. CARRYOVER
Maximum carryover: 40 hours per calendar year.
Use-it-or-lose-it: Any hours above 40 on December 31 are forfeited.
Directors and above: maximum 80 hours carryover.

3. HOLIDAYS
10 paid company holidays per year:
- New Year's Day, MLK Day, Memorial Day, Independence Day
- Labor Day, Thanksgiving (2 days), Christmas (2 days), 1 Floating Holiday

4. SICK LEAVE
Separate from PTO. 8 hours accrued per month = 96 hours/year (12 days).
Sick leave may be used for personal illness, family care, or medical appointments.

5. PARENTAL LEAVE
Birthing parent: 16 weeks paid leave.
Non-birthing parent: 8 weeks paid leave.
Adoption: 8 weeks paid leave.
Eligibility: 12 months of continuous employment.
EOF

# 3. Upload to MinIO
echo "[3/4] Uploading documents to MinIO..."
for file in "$SAMPLE_DIR"/*.txt; do
    filename=$(basename "$file")
    docker run --rm --network ragpipeline_ragpipeline-net \
        -v "$SAMPLE_DIR:/data" \
        --entrypoint "" \
        minio/mc:latest \
        sh -c "mc cp /data/$filename $MINIO_ALIAS/$BUCKET/"
    echo "  Uploaded: $filename"
done

# 4. Verify
echo "[4/4] Verifying uploads..."
docker run --rm --network ragpipeline_ragpipeline-net \
    --entrypoint "" \
    minio/mc:latest \
    sh -c "mc ls $MINIO_ALIAS/$BUCKET/"

echo ""
echo "=== Sample Data Generated ==="
echo "5 corporate documents uploaded to MinIO bucket '$BUCKET'"
echo ""
echo "Next step — trigger ingestion:"
echo "  curl -X POST http://localhost/api/v1/ingest \\"
echo "    -H 'Content-Type: application/json' \\"
echo "    -H 'Authorization: Bearer <token>' \\"
echo "    -d '{\"tenant_id\":\"00000000-0000-0000-0000-000000000001\",\"source_id\":\"SOURCE_UUID\",\"mode\":\"full\"}'"
