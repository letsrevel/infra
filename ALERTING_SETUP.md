# Alerting & Dashboard Setup Guide

This guide explains how to configure Prometheus Alertmanager with Pushover notifications and manage Grafana dashboards.

## Table of Contents

- [Pushover Setup](#pushover-setup)
- [Alert Configuration](#alert-configuration)
- [Available Alerts](#available-alerts)
- [Dashboard Management](#dashboard-management)
- [Testing Alerts](#testing-alerts)
- [Troubleshooting](#troubleshooting)

---

## Pushover Setup

Pushover provides instant push notifications to your phone/desktop for critical alerts.

### 1. Create Pushover Account

1. Go to [pushover.net](https://pushover.net/) and sign up
2. Download the Pushover app on your phone (iOS/Android)
3. Note your **User Key** (shown on the dashboard)

### 2. Create Application Token

1. In Pushover dashboard, click "Create an Application/API Token"
2. Fill in:
   - **Name**: Revel Alerts
   - **Type**: Application
   - **Description**: Production alerts for Revel application
3. Submit and note the **API Token/Key**

### 3. Configure Environment Variables

Add to your `.env` file:

```bash
# Pushover credentials
PUSHOVER_USER_KEY=your_user_key_from_step_1
PUSHOVER_APP_TOKEN=your_app_token_from_step_2
```

### 4. Restart Alertmanager

```bash
docker compose restart alertmanager
```

---

## Alert Configuration

### Alert Severities

Alerts are categorized into three severity levels:

| Severity | Priority | Behavior | Use Case |
|----------|----------|----------|----------|
| **critical** | Emergency (2) | Bypasses quiet hours, requires acknowledgment, retries every 60s | Service down, database down, disk full |
| **warning** | High (1) | Bypasses quiet hours, normal notification | High error rates, resource pressure, slow performance |
| **info** | Normal (0) | Respects quiet hours | Informational events, high traffic |

### Alert Grouping

Alerts are grouped by:
- `alertname` - Type of alert
- `cluster` - Deployment cluster
- `service` - Affected service

This reduces notification spam by bundling related alerts.

### Notification Timing

- **Critical**: Sent after 10s, repeats every 30m
- **Warning**: Sent after 30s, repeats every 2h
- **Info**: Sent after 30s, repeats every 12h

---

## Available Alerts

### Infrastructure Alerts (`alerts/infrastructure.yml`)

> The host-resource alerts (**HighCPUUsage**, **HighMemoryUsage**, **DiskSpaceLow**,
> **DiskSpaceCritical**) are backed by the `node_exporter` service (job `node`).
> The disk alerts filter out virtual filesystems (tmpfs, container overlays,
> `/dev/shm`) by `fstype` so they only page on real disks.

#### Critical
- **ServiceDown** - Any monitored service is unreachable
- **PostgresDown** - Database is down
- **DiskSpaceCritical** - Less than 5% disk space remaining
- **RedisDown** - Redis cache is down
- **RedisKeysEvicted** - Redis evicted keys (working set exceeds maxmemory)
- **RedisRejectingWrites** - Redis returning OOM errors; Celery publishes and cache writes failing

#### Warning
- **HighCPUUsage** - CPU above 90% for 5 minutes
- **HighMemoryUsage** - Memory above 90% for 5 minutes
- **DiskSpaceLow** - Less than 10% disk space remaining
- **HighDatabaseConnections** - Above 80% of max_connections
- **RedisMemoryHigh** - Redis memory above 90%
- **RedisConnectionsHigh** - More than 100 Redis connections
- **LokiDown** - Log aggregation service down
- **TempoDown** - Tracing service down
- **PrometheusStorageLow** - Prometheus storage above 85%
- **WebhooksQueueBacklog** - More than 500 tasks in the `webhooks` queue for 10 minutes
- **WebhooksWorkerStalled** - The `webhooks` queue was never empty and did not shrink for 10 minutes (the `celery_webhooks` worker is down or hung)

> The two webhook alerts read `redis_key_size{key="webhooks"}`. `redis-exporter` exports it
> through `REDIS_EXPORTER_CHECK_SINGLE_KEYS`. Celery workers export no metrics and are not
> scraped, so there are no other Celery alerts. A worker that is down shows as a queue that
> does not drain. An idle dead worker with an empty queue does not alert. Rule tests: `observability/alerts-tests/` (`promtool test rules`).

### Application Alerts (`alerts/application.yml`)

#### Critical
- **ApplicationDown** - Health check endpoint failing
- **HighHTTPErrorRate** - 5xx errors above 5%
- **StripeSessionTotalMismatch** - A Stripe checkout session total did not match the expected total
- **StripeSessionPaidWithoutPayments** - A Stripe session was paid but has no Payment records

#### Warning
- **HighHTTP4xxRate** - 4xx errors above 20% on routed views (unrouted scanner 404s and the TLS ask check excluded)
- **SlowHTTPRequests** - 95th percentile latency above 2s
- **SlowMetricsScrape** - `/metrics` on web takes over 2s (dead-worker metric files piling up in the multiproc tmpfs)
- **ClamAVDown** - Antivirus scanning disabled
- **HighAuthenticationFailureRate** - Possible brute force attack
- **ElevatedRateLimiting** - Sustained HTTP 429s (throttling); see `docs/runbooks/rate-limit-429s.md` in revel-backend

- **PostDeployTaskFailed** - A post-deploy task is in the FAILED state for 10 minutes. The `web` container exports `revel_post_deploy_tasks_failed{task_id}` from the database at scrape time (revel-backend#1715)

> The `telegram` container exports no metrics and is not scraped, so the old `TelegramBotDown` rule could never fire and was removed (infra#77). The bot is now watched through its heartbeat log line: see the Loki alerts below.

#### Info
- **LowActiveUsers** - Fewer than 20 real requests (scrapes and healthchecks excluded) in the past hour, for 2h
- **HighUserRegistrationRate** - Unusual signup activity
- **HighRequestRate** - Traffic above 1000 req/s

### Frontend Alerts (`alerts/frontend.yml`)

#### Critical
- **FrontendHighErrorRate** - 5xx share above 5% and at least 25 5xx responses in 5 minutes, or 5xx share above 50%, at least 25 5xx responses in 30 minutes and a 5xx in the last 5 minutes (a full outage on a quiet instance). Both branches give one alert, so a switch between them does not restart `for`. The alert stays silent while the backend 429 rate is at least half of the frontend 5xx rate: one client that floods the site is rate limited, and an old frontend turned those 429s into 5xx (infra#115). Frontend fe#1368 passes 429 through, but the clause stays for old frontend versions and other mappings
- **NoSuccessfulLogins** - No successful login in 12 hours, although the API has live traffic
- **CanaryLoginFailed** - The synthetic login canary has not succeeded for more than 30 minutes

#### Warning
- **FrontendDown** - The frontend metrics endpoint is down
- **FrontendSSRErrors** - Unhandled SSR errors are elevated

### Loki Alerts (`loki-rules/refunds.yaml`, `loki-rules/subscriptions.yaml`, `loki-rules/telegram.yaml`)

The Loki ruler evaluates these rules (tenant `fake`, mounted read-only at `/loki/rules-local/fake`).
Each rule matches a backend structlog event name as the log line.
The Pushover warning and info messages show only the summary, so each Loki rule summary states the action.

#### Critical
- **RefundFailed** - An automatic refund failed or could not start
- **RefundFailedAfterCreated** - A refund that Revel recorded failed later at Stripe
- **AccountDeletionFailed** - An account deletion failed
- **SubscriptionPaidWhileTerminal** - An invoice was paid for a cancelled or expired subscription
- **SubscriptionCheckoutPaidButUnlinked** - A completed (usually paid) subscription checkout is not linked after a day. It repeats each night until fixed
- **SubscriptionPaidWhileBlacklisted** - A hard-blacklisted user has an active subscription. It repeats each night until cancelled, also without a new payment

#### Warning
- **SubscriptionCheckoutWhileTerminal** - A checkout completed for a cancelled or expired subscription
- **SubscriptionCheckoutWithoutRow** - A completed (usually paid) subscription checkout matches no local subscription
- **SubscriptionPaidWhilePaused** - An invoice was paid while the subscription was paused
- **SubscriptionPaymentIntentUnresolved** - A membership payment was recorded without a PaymentIntent id
- **TelegramBotNoHeartbeat** - No `telegram_bot_heartbeat` log line for 15 minutes (the bot logs one every 5 minutes). It stays silent when the bot logged no heartbeat in the last 7 days, for example a deploy without the `telegram` profile (infra#114)
- **TelegramBotRestartLoop** - More than 6 heartbeats in 15 minutes. Each start logs one at once, so this means the container restarts again and again. The heartbeat shows that the event loop runs. It does not prove that polling works

#### Info
- **AccountErasureNotQueued** - An admin or ban account deletion was not queued. No automatic retry: queue it again by hand. It is info, so it does not page at night
- **AccountDeletionNotQueued** - A self-service account deletion was not queued. The stale-deletion sweep queues it again within about 24 hours

#### Subscription alert runbook

Check the invoice or session amount in Stripe before a refund. If the amount is 0, do not refund.
A completed checkout is not always paid: a delayed method (for example SEPA) can still be processing.

**Find the organization.** The `subscription_id` in the line metadata opens the subscription in Django admin
(Membership subscriptions). That page links the organization and so its Stripe account.
`SubscriptionCheckoutWithoutRow` has no `subscription_id`. In Django admin, open the Stripe webhook events.
Filter by the event type `checkout.session.completed` and the time. The payload holds the `session_id`,
and the `account` field names the Stripe account.

**A payment without a PaymentIntent, refunded too early.** The refund does not mark the Revel payment.
A resend of `charge.refunded` does not repair it. For a full refund, do these steps in a Django shell
(`docker compose exec web python manage.py shell`):

1. Get the `MembershipPayment` by its `stripe_invoice_id`.
2. Set `stripe_payment_intent_id` and save the payment.
3. Run `refund_payment(payment, recorded_by=None)` from `events.service.subscription.refunds`.

This marks the payment as refunded. A full refund of the current period also cancels the subscription.
`refund_payment` does not create a credit note.

**A checkout event that is too old to resend.** Stripe resends an event for 15 days from the Dashboard
and for 30 days with the CLI (`stripe events resend`). After that, do these steps:

1. In Stripe, get the subscription id (`sub_...`) of the session.
2. In a Django shell, set `stripe_subscription_id` on the `MembershipSubscription` (`subscription_id`) and save it.
3. Wait for the nightly reconcile. It activates the subscription and records the latest paid invoice.
4. Check for older paid invoices in Stripe. The reconcile does not record them.

---

## Alert Customization

### Modifying Alert Thresholds

Edit alert files in `observability/alerts/`:

```yaml
- alert: HighHTTPErrorRate
  expr: (sum(rate(django_http_responses_total_by_status_total{status=~"5.."}[5m])) / sum(rate(django_http_responses_total_by_status_total[5m]))) * 100 > 5  # Change threshold here
  for: 5m  # Change duration here
  labels:
    severity: critical  # Change severity here
```

### Adding New Alerts

Create a new alert rule:

```yaml
- alert: YourCustomAlert
  expr: your_prometheus_query > threshold
  for: 5m
  labels:
    severity: warning
  annotations:
    summary: "Brief description"
    description: "Detailed description with {{ $value }}"
```

Then reload Prometheus:

```bash
docker compose exec prometheus kill -HUP 1
```

### Inhibition Rules

Alertmanager includes inhibition rules to prevent alert fatigue:

- When **ServiceDown** fires, suppress **high latency** warnings
- When **PostgresDown** fires, suppress **connection** warnings

Add more in `observability/alertmanager-config.yml`:

```yaml
inhibit_rules:
  - source_match:
      severity: 'critical'
      alertname: 'YourCriticalAlert'
    target_match:
      severity: 'warning'
    equal: ['service']
```

---

## Dashboard Management

### Accessing Dashboards

Grafana is available at: `https://grafana.letsrevel.io`

Default credentials (change in `.env`):
- Username: `${GRAFANA_ADMIN_USER}`
- Password: `${GRAFANA_ADMIN_PASSWORD}`

### Pre-configured Dashboards

1. **System Overview** (`system-overview.json`)
   - Service health status (Web, PostgreSQL, Redis)
   - Active alerts count
   - HTTP request rate
   - Response status distribution

2. **Revel System Health Overview** (`revel-health-overview.json`)
   - Services down, firing alerts, canary login age
   - Backend and frontend request rate, 5xx percentage and p95 latency
   - Request rate and latency percentiles

More dashboards can be added to `observability/dashboards/` directory.

### Creating Custom Dashboards

#### Method 1: Grafana UI

1. Create dashboard in Grafana UI
2. Click "Dashboard settings" (gear icon)
3. Select "JSON Model"
4. Copy JSON
5. Save to `observability/dashboards/<name>.json`
6. Auto-loaded within 30 seconds

#### Method 2: Import from Grafana.com

1. Browse [grafana.com/grafana/dashboards](https://grafana.com/grafana/dashboards/)
2. Find dashboard (e.g., "Django" or "PostgreSQL")
3. Note the dashboard ID
4. In Grafana UI: Dashboards → Import → Enter ID
5. Configure datasources (use "Prometheus")
6. Export as JSON and save to `observability/dashboards/`

### Recommended Community Dashboards

- **PostgreSQL Database**: Dashboard ID `9628`
- **Redis**: Dashboard ID `763`
- **Node Exporter Full**: Dashboard ID `1860` (host metrics; `node_exporter` is deployed)
- **Django Application**: Dashboard ID `12544`

### Dashboard Provisioning

Dashboards are automatically provisioned on startup via:
- `grafana-dashboard-provisioning.yaml` - Provisioning config
- `dashboards/` directory - Dashboard JSON files

Settings:
- `allowUiUpdates: true` - Can edit dashboards in UI
- `updateIntervalSeconds: 30` - Checks for changes every 30s
- `foldersFromFilesStructure: true` - Organizes by directory structure

---

## Testing Alerts

### Test Alert Configuration

Check Alertmanager config is valid:

```bash
docker compose exec alertmanager amtool check-config /etc/alertmanager/alertmanager.yml
```

### Test the rules

Run this command from the repo root. The shell in the container expands the globs.

```bash
docker run --rm -v "$PWD/observability:/o" --entrypoint sh prom/prometheus:v2.53.0 \
  -c 'promtool check rules /o/alerts/*.yml && promtool test rules /o/alerts-tests/*.test.yml'
```

### Check that every rule metric exists

Do this check after you add or change a rule (infra#77).

1. For each metric name in `observability/alerts/*.yml`, run `count({__name__="<metric>"})`.
2. Use Grafana Explore, or `http://localhost:9090` on the server.
3. Set a long time range.
4. A name with no series does not always mean a broken rule. Do these checks first:
   1. Check `up{job="<exporter>"}`. A down exporter is not a rule fault.
   2. Check if the metric is lazy. Some counters and labelled series appear only after the first event (for example `frontend_ssr_errors_total` or `redis_errors_total{err="OOM"}`). A lazy metric with no events has no series.
5. Change or remove the rule only when the exporter is up, the metric is not lazy, and the name is still absent. Compare the name with the `/metrics` output of the exporter.

### Verify Pushover Integration

Trigger a test notification:

```bash
curl -X POST https://api.pushover.net/1/messages.json \
  -d "token=YOUR_APP_TOKEN" \
  -d "user=YOUR_USER_KEY" \
  -d "message=Test alert from Revel" \
  -d "title=Test Alert"
```

### View Active Alerts

- **Prometheus**: `http://localhost:9090/alerts`
- **Alertmanager**: `http://localhost:9093/#/alerts`
- **Grafana**: Built-in alerting page

### Silence Alerts

During maintenance windows:

```bash
# Silence alerts for 2 hours
docker compose exec alertmanager amtool silence add alertname="HighCPUUsage" --duration=2h --comment="Planned maintenance"
```

---

## Troubleshooting

### Alerts Not Firing

1. **Check Prometheus is evaluating rules**:
   ```bash
   docker compose logs prometheus | grep -i "rule evaluation"
   ```

2. **Verify alert rules loaded**:
   ```bash
   curl http://localhost:9090/api/v1/rules
   ```

3. **Check alert is firing**:
   ```bash
   curl http://localhost:9090/api/v1/alerts
   ```

### Pushover Notifications Not Received

1. **Check Alertmanager logs**:
   ```bash
   docker compose logs alertmanager | grep -i pushover
   ```

2. **Verify environment variables**:
   ```bash
   docker compose exec alertmanager env | grep PUSHOVER
   ```

3. **Test Pushover credentials**:
   ```bash
   curl -X POST https://api.pushover.net/1/users/validate.json \
     -d "token=YOUR_APP_TOKEN" \
     -d "user=YOUR_USER_KEY"
   ```

4. **Check Pushover app settings**: Ensure notifications are enabled

### Alert Grouping Issues

View current alert groups in Alertmanager:

```bash
curl http://localhost:9093/api/v2/alerts/groups
```

Adjust grouping in `alertmanager-config.yml`:

```yaml
route:
  group_by: ['alertname', 'cluster']  # Modify as needed
  group_wait: 30s
  group_interval: 5m
```

### Dashboards Not Loading

1. **Check dashboard provisioning logs**:
   ```bash
   docker compose logs grafana | grep -i dashboard
   ```

2. **Verify JSON syntax**:
   ```bash
   cat observability/dashboards/system-overview.json | jq .
   ```

3. **Check file permissions**:
   ```bash
   ls -la observability/dashboards/
   ```

### Datasource Connection Issues

Test datasource connectivity:

```bash
# From Grafana container
docker compose exec grafana curl http://prometheus:9090/-/healthy
docker compose exec grafana curl http://loki:3100/ready
docker compose exec grafana curl http://tempo:3200/ready
```

---

## Resource Usage

Additional resources for alerting and dashboards:

| Service | Memory | CPU | Purpose |
|---------|--------|-----|---------|
| alertmanager | 256MB | 0.5 | Alert routing and Pushover integration |
| blackbox-exporter | 128MB | 0.25 | Health check probing |
| node_exporter | 128MB | 0.25 | Host metrics (CPU, memory, disk, load, network) |

Total additional: **512MB RAM, 1.0 CPUs** (~1.6% RAM, 12.5% CPU on CCX33)

---

## Security Notes

- Pushover tokens in `.env` are mounted as environment variables
- Alertmanager is only accessible within Docker network
- Consider using secrets management for production (Docker secrets, Vault)
- Grafana admin credentials should be rotated regularly

---

## Next Steps

1. ✅ Configure Pushover credentials in `.env`
2. ✅ Test alert notifications
3. ✅ Customize alert thresholds for your traffic patterns
4. ✅ Create custom Grafana dashboards
5. ✅ Set up silence rules for maintenance windows
6. ✅ Document on-call procedures

For more information, see:
- [Prometheus Alerting](https://prometheus.io/docs/alerting/latest/overview/)
- [Pushover API](https://pushover.net/api)
- [Grafana Dashboards](https://grafana.com/docs/grafana/latest/dashboards/)
