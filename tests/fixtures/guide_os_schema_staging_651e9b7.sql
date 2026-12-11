CREATE TABLE google_calendar_generations (
            id INTEGER PRIMARY KEY AUTOINCREMENT
        );
CREATE TABLE google_calendar_connections (
            user_id INTEGER NOT NULL REFERENCES users(user_id),
            account_key TEXT NOT NULL CHECK(length(account_key) > 0),
            status TEXT NOT NULL CHECK(status IN ('connected', 'disconnected')),
            generation INTEGER NOT NULL CHECK(typeof(generation) = 'integer' AND generation > 0),
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY(user_id, account_key)
        );
CREATE TABLE google_calendar_credentials (
            user_id INTEGER NOT NULL, account_key TEXT NOT NULL,
            ciphertext BLOB NOT NULL CHECK(typeof(ciphertext) = 'blob' AND length(ciphertext) > 0),
            key_version TEXT NOT NULL CHECK(length(key_version) > 0),
            PRIMARY KEY(user_id, account_key),
            FOREIGN KEY(user_id, account_key)
                REFERENCES google_calendar_connections(user_id, account_key) ON DELETE CASCADE
        );
CREATE TABLE google_calendar_calendars (
            user_id INTEGER NOT NULL, account_key TEXT NOT NULL,
            calendar_key TEXT NOT NULL CHECK(length(calendar_key) > 0),
            selected INTEGER NOT NULL CHECK(selected IN (0, 1)),
            timezone TEXT NOT NULL CHECK(length(timezone) > 0), checkpoint TEXT,
            PRIMARY KEY(user_id, account_key, calendar_key),
            FOREIGN KEY(user_id, account_key)
                REFERENCES google_calendar_connections(user_id, account_key) ON DELETE CASCADE
        );
CREATE TABLE google_calendar_sync_checkpoints (
            user_id INTEGER NOT NULL, account_key TEXT NOT NULL, calendar_key TEXT NOT NULL,
            generation INTEGER NOT NULL CHECK(generation > 0),
            grant_epoch INTEGER NOT NULL CHECK(grant_epoch >= 0),
            query_fingerprint BLOB NOT NULL CHECK(length(query_fingerprint) = 32),
            sync_token TEXT NOT NULL CHECK(length(sync_token) BETWEEN 1 AND 4096),
            needs_rescan INTEGER NOT NULL CHECK(needs_rescan IN (0, 1)),
            PRIMARY KEY(user_id, account_key, calendar_key),
            FOREIGN KEY(user_id, account_key, calendar_key)
                REFERENCES google_calendar_calendars(user_id, account_key, calendar_key) ON DELETE CASCADE
        );
CREATE TABLE google_calendar_sync_progress (
            user_id INTEGER NOT NULL, account_key TEXT NOT NULL, calendar_key TEXT NOT NULL,
            generation INTEGER NOT NULL CHECK(generation > 0),
            grant_epoch INTEGER NOT NULL CHECK(grant_epoch >= 0),
            credential_tag BLOB NOT NULL CHECK(length(credential_tag) = 32),
            query_version TEXT NOT NULL, window_start TEXT NOT NULL, window_end TEXT NOT NULL,
            query_fingerprint BLOB NOT NULL CHECK(length(query_fingerprint) = 32),
            claim_epoch INTEGER NOT NULL CHECK(claim_epoch > 0),
            lease_until INTEGER NOT NULL CHECK(lease_until > 0),
            mode TEXT NOT NULL CHECK(mode IN ('initial', 'incremental', 'recovery')),
            position INTEGER NOT NULL CHECK(position BETWEEN 0 AND 100),
            base_sync_token TEXT CHECK(length(base_sync_token) BETWEEN 1 AND 4096),
            next_page_token TEXT CHECK(length(next_page_token) BETWEEN 1 AND 4096),
            seen_pages TEXT NOT NULL,
            last_transition BLOB CHECK(length(last_transition) = 32),
            complete INTEGER NOT NULL CHECK(complete IN (0, 1)),
            CHECK((mode = 'incremental') = (base_sync_token IS NOT NULL)),
            CHECK((position = 0 AND last_transition IS NULL AND next_page_token IS NULL AND complete = 0)
                OR (position > 0 AND last_transition IS NOT NULL
                    AND (complete = 0) = (next_page_token IS NOT NULL))),
            PRIMARY KEY(user_id, account_key, calendar_key),
            FOREIGN KEY(user_id, account_key, calendar_key)
                REFERENCES google_calendar_calendars(user_id, account_key, calendar_key) ON DELETE CASCADE
        );
CREATE TABLE google_calendar_pending_events (
            user_id INTEGER NOT NULL, account_key TEXT NOT NULL, calendar_key TEXT NOT NULL,
            occurrence_key TEXT NOT NULL, processing_order INTEGER NOT NULL CHECK(processing_order BETWEEN 0 AND 3),
            event_json TEXT NOT NULL,
            PRIMARY KEY(user_id, account_key, calendar_key, occurrence_key),
            FOREIGN KEY(user_id, account_key, calendar_key)
                REFERENCES google_calendar_sync_progress(user_id, account_key, calendar_key) ON DELETE CASCADE
        );
CREATE TABLE google_calendar_schedule (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL, account_key TEXT NOT NULL, calendar_key TEXT NOT NULL,
            due_at INTEGER NOT NULL DEFAULT 0 CHECK(due_at >= 0),
            revision INTEGER NOT NULL DEFAULT 0,
            failures INTEGER NOT NULL DEFAULT 0 CHECK(failures BETWEEN 0 AND 6),
            UNIQUE(user_id, account_key, calendar_key),
            FOREIGN KEY(user_id, account_key, calendar_key)
                REFERENCES google_calendar_calendars(user_id, account_key, calendar_key) ON DELETE CASCADE
        );
CREATE INDEX idx_google_calendar_schedule_due
            ON google_calendar_schedule(due_at, user_id, account_key, calendar_key);
CREATE TRIGGER google_calendar_schedule_selected
        AFTER INSERT ON google_calendar_calendars WHEN NEW.selected = 1
        BEGIN
            INSERT INTO google_calendar_schedule(user_id, account_key, calendar_key)
                VALUES (NEW.user_id, NEW.account_key, NEW.calendar_key);
        END;
CREATE TRIGGER google_calendar_schedule_changed
        AFTER UPDATE OF selected, timezone ON google_calendar_calendars
        WHEN OLD.selected <> NEW.selected OR OLD.timezone <> NEW.timezone
        BEGIN
            DELETE FROM google_calendar_schedule WHERE user_id = OLD.user_id
                AND account_key = OLD.account_key AND calendar_key = OLD.calendar_key;
            INSERT INTO google_calendar_schedule(user_id, account_key, calendar_key)
                SELECT NEW.user_id, NEW.account_key, NEW.calendar_key WHERE NEW.selected = 1;
        END;
CREATE TRIGGER google_calendar_sync_invalidate_selection
        AFTER UPDATE OF selected, timezone ON google_calendar_calendars
        WHEN OLD.selected <> NEW.selected OR OLD.timezone <> NEW.timezone
        BEGIN
            DELETE FROM google_calendar_sync_progress WHERE user_id = OLD.user_id
                AND account_key = OLD.account_key AND calendar_key = OLD.calendar_key;
            DELETE FROM google_calendar_sync_checkpoints WHERE user_id = OLD.user_id
                AND account_key = OLD.account_key AND calendar_key = OLD.calendar_key;
        END;
CREATE TABLE google_calendar_sources (
            user_id INTEGER NOT NULL, account_key TEXT NOT NULL, calendar_key TEXT NOT NULL,
            occurrence_key TEXT NOT NULL CHECK(length(occurrence_key) > 0),
            event_id TEXT NOT NULL CHECK(length(event_id) > 0),
            series_id TEXT, original_start_type TEXT, original_start TEXT,
            disposition TEXT NOT NULL DEFAULT 'candidate'
                CHECK(disposition IN ('candidate', 'ignored', 'linked', 'tour_deleted', 'source_removed')),
            source_revision TEXT NOT NULL CHECK(length(source_revision) > 0),
            confirmation_fingerprint TEXT,
            confirmation_revision TEXT,
            tour_group_id TEXT,
            PRIMARY KEY(user_id, account_key, calendar_key, occurrence_key),
            UNIQUE(user_id, account_key, calendar_key, event_id),
            CHECK((series_id IS NULL AND original_start_type IS NULL AND original_start IS NULL)
                OR (series_id IS NOT NULL AND length(series_id) > 0
                    AND original_start_type IS NOT NULL
                    AND original_start_type IN ('date', 'dateTime')
                    AND original_start IS NOT NULL AND length(original_start) > 0)),
            CHECK((disposition IN ('linked', 'tour_deleted') AND tour_group_id IS NOT NULL
                    AND length(tour_group_id) > 0 AND confirmation_fingerprint IS NOT NULL
                    AND length(confirmation_fingerprint) > 0 AND confirmation_revision IS NOT NULL
                    AND length(confirmation_revision) > 0)
                OR (disposition NOT IN ('linked', 'tour_deleted') AND tour_group_id IS NULL
                    AND confirmation_fingerprint IS NULL AND confirmation_revision IS NULL)),
            FOREIGN KEY(user_id, account_key, calendar_key)
                REFERENCES google_calendar_calendars(user_id, account_key, calendar_key) ON DELETE CASCADE
        );
CREATE TABLE google_calendar_candidates (
            user_id INTEGER NOT NULL, account_key TEXT NOT NULL, calendar_key TEXT NOT NULL,
            occurrence_key TEXT NOT NULL,
            generation INTEGER NOT NULL CHECK(typeof(generation) = 'integer' AND generation > 0),
            source_revision TEXT NOT NULL CHECK(length(source_revision) > 0),
            source_snapshot TEXT NOT NULL, draft_content TEXT NOT NULL,
            daily_rate INTEGER,
            rate_explicit INTEGER NOT NULL CHECK(rate_explicit IN (0, 1)),
            CHECK((rate_explicit = 0 AND daily_rate IS NULL)
                OR (rate_explicit = 1 AND typeof(daily_rate) = 'integer'
                    AND daily_rate >= 0 AND daily_rate <= 9223372036854775807)),
            PRIMARY KEY(user_id, account_key, calendar_key, occurrence_key),
            FOREIGN KEY(user_id, account_key, calendar_key, occurrence_key)
                REFERENCES google_calendar_sources(user_id, account_key, calendar_key, occurrence_key)
                ON DELETE CASCADE
        );
CREATE TABLE google_calendar_apply_commands (
            user_id INTEGER NOT NULL, command_key TEXT NOT NULL,
            input_hash TEXT NOT NULL, result_json TEXT NOT NULL,
            PRIMARY KEY(user_id, command_key)
        );
CREATE TABLE google_calendar_source_reviews (
            user_id INTEGER NOT NULL, account_key TEXT NOT NULL,
            calendar_key TEXT NOT NULL, occurrence_key TEXT NOT NULL,
            baseline_revision TEXT, baseline_snapshot TEXT,
            current_revision TEXT NOT NULL, current_snapshot TEXT,
            source_removed INTEGER NOT NULL CHECK(source_removed IN (0, 1)),
            CHECK(baseline_snapshot IS NULL OR baseline_revision IS NOT NULL),
            CHECK(source_removed = 0 OR current_snapshot IS NULL),
            PRIMARY KEY(user_id, account_key, calendar_key, occurrence_key),
            FOREIGN KEY(user_id, account_key, calendar_key, occurrence_key)
                REFERENCES google_calendar_sources(user_id, account_key, calendar_key, occurrence_key)
                ON DELETE CASCADE
        );
CREATE TABLE google_calendar_oauth_epochs (
            user_id INTEGER NOT NULL REFERENCES users(user_id),
            environment TEXT NOT NULL
                CHECK(environment IN ('development','test','staging','production')),
            epoch INTEGER NOT NULL CHECK(typeof(epoch) = 'integer' AND epoch > 0),
            PRIMARY KEY(user_id, environment)
        );
CREATE TABLE google_calendar_oauth_attempts (
            state_digest BLOB NOT NULL PRIMARY KEY
                CHECK(typeof(state_digest) = 'blob' AND length(state_digest) = 32),
            user_id INTEGER NOT NULL, environment TEXT NOT NULL,
            session_binding BLOB NOT NULL
                CHECK(typeof(session_binding) = 'blob' AND length(session_binding) = 32),
            guard_epoch INTEGER NOT NULL CHECK(typeof(guard_epoch) = 'integer' AND guard_epoch > 0),
            redirect_uri TEXT NOT NULL CHECK(length(redirect_uri) BETWEEN 1 AND 2048),
            client_binding BLOB NOT NULL
                CHECK(typeof(client_binding) = 'blob' AND length(client_binding) = 32),
            created_at INTEGER NOT NULL CHECK(typeof(created_at) = 'integer' AND created_at >= 0),
            expires_at INTEGER NOT NULL CHECK(typeof(expires_at) = 'integer'
                AND expires_at > created_at AND expires_at <= created_at + 600),
            status TEXT NOT NULL CHECK(status IN ('pending','consumed','invalidated')),
            verifier_ciphertext BLOB, key_version TEXT, consumed_at INTEGER,
            CHECK((status = 'pending' AND typeof(verifier_ciphertext) = 'blob'
                    AND length(verifier_ciphertext) BETWEEN 33 AND 512
                    AND key_version IS NOT NULL AND length(key_version) BETWEEN 1 AND 32)
                OR (status != 'pending' AND verifier_ciphertext IS NULL AND key_version IS NULL)),
            CHECK((status = 'consumed' AND consumed_at IS NOT NULL
                    AND typeof(consumed_at) = 'integer' AND consumed_at >= created_at
                    AND consumed_at < expires_at)
                OR (status != 'consumed' AND consumed_at IS NULL)),
            FOREIGN KEY(user_id, environment)
                REFERENCES google_calendar_oauth_epochs(user_id, environment) ON DELETE CASCADE
        );
CREATE UNIQUE INDEX idx_google_oauth_pending_owner
            ON google_calendar_oauth_attempts(user_id, environment) WHERE status = 'pending';
CREATE INDEX idx_google_oauth_expiry
            ON google_calendar_oauth_attempts(user_id, environment, expires_at);
CREATE TABLE google_calendar_grant_fences (
            grant_key BLOB NOT NULL PRIMARY KEY
                CHECK(typeof(grant_key) = 'blob' AND length(grant_key) = 32),
            epoch INTEGER NOT NULL CHECK(typeof(epoch) = 'integer' AND epoch > 0),
            phase TEXT NOT NULL CHECK(phase IN
                ('clear','not_dispatched','in_flight','succeeded','rejected','ambiguous')),
            operation_id BLOB,
            updated_at INTEGER NOT NULL CHECK(typeof(updated_at) = 'integer' AND updated_at >= 0),
            CHECK((phase = 'clear' AND operation_id IS NULL) OR
                (phase != 'clear' AND typeof(operation_id) = 'blob' AND length(operation_id) = 32))
        );
CREATE TABLE google_calendar_credential_publications (
            user_id INTEGER NOT NULL, account_key TEXT NOT NULL,
            grant_epoch INTEGER NOT NULL CHECK(typeof(grant_epoch) = 'integer' AND grant_epoch >= 0),
            PRIMARY KEY(user_id, account_key),
            FOREIGN KEY(user_id, account_key)
                REFERENCES google_calendar_credentials(user_id, account_key) ON DELETE CASCADE
        );
CREATE TABLE daily_tips (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL REFERENCES users(user_id),
        tip_date TEXT NOT NULL CHECK(length(tip_date) = 10),
        amount INTEGER NOT NULL CHECK(typeof(amount) = 'integer'
            AND amount >= 0 AND amount <= 1000000000),
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        UNIQUE(user_id, tip_date)
    );
CREATE TABLE tours (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL,
        company TEXT NOT NULL,
        city TEXT NOT NULL,
        start_date TEXT NOT NULL,
        end_date TEXT NOT NULL,
        status TEXT NOT NULL,
        income INTEGER,
        payment_status TEXT DEFAULT 'unpaid',
        note TEXT,
        entry_type TEXT NOT NULL DEFAULT 'tour',
        tour_group_id TEXT,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP
    , title TEXT, start_time TEXT, end_time TEXT, source TEXT NOT NULL DEFAULT 'guide_os_bot', day_locations_json TEXT);
CREATE INDEX idx_tours_user_dates
    ON tours(user_id, start_date, end_date)
    ;
CREATE INDEX idx_tours_user_status_entry_type
    ON tours(user_id, status, entry_type)
    ;
CREATE INDEX idx_tours_user_payment_status
    ON tours(user_id, payment_status)
    ;
CREATE INDEX idx_tours_user_group
    ON tours(user_id, tour_group_id)
    ;
CREATE TABLE users (
        user_id INTEGER PRIMARY KEY,
        first_seen TEXT DEFAULT CURRENT_TIMESTAMP,
        last_seen TEXT DEFAULT CURRENT_TIMESTAMP
    , notifications_enabled INTEGER NOT NULL DEFAULT 0, notification_time TEXT NOT NULL DEFAULT '21:00', last_tour_reminder_date TEXT, display_name TEXT, guide_types_json TEXT NOT NULL DEFAULT '[]', guide_languages_json TEXT NOT NULL DEFAULT '[]', acquisition_source TEXT, acquisition_recorded_at TEXT, guide_os_id TEXT);
CREATE UNIQUE INDEX idx_users_guide_os_id
            ON users(guide_os_id)
            ;
CREATE TRIGGER trg_users_guide_os_id_immutable
        BEFORE UPDATE OF guide_os_id ON users
        FOR EACH ROW
        WHEN
            OLD.guide_os_id IS NOT NULL
            AND OLD.guide_os_id != ''
            AND (
                NEW.guide_os_id IS NULL
                OR NEW.guide_os_id = ''
                OR NEW.guide_os_id != OLD.guide_os_id
            )
        BEGIN
            SELECT RAISE(ABORT, 'guide_os_id is immutable');
        END;
CREATE INDEX idx_users_last_seen
    ON users(last_seen)
    ;
CREATE INDEX idx_users_acquisition_source_recorded_at
    ON users(acquisition_source, acquisition_recorded_at)
    ;
CREATE TABLE personal_places (
        public_id TEXT PRIMARY KEY,
        user_id INTEGER NOT NULL,
        name TEXT NOT NULL CHECK(length(trim(name)) BETWEEN 1 AND 100),
        category TEXT CHECK(category IS NULL OR length(category) <= 100),
        general_location TEXT CHECK(
            general_location IS NULL OR length(general_location) <= 200
        ),
        landmark TEXT CHECK(landmark IS NULL OR length(landmark) <= 200),
        note TEXT CHECK(note IS NULL OR length(note) <= 500),
        status TEXT NOT NULL CHECK(status IN ('active', 'inactive')),
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        CHECK(
            length(public_id) = 38
            AND substr(public_id, 1, 6) = 'place_'
            AND substr(public_id, 7) NOT GLOB '*[^0-9a-f]*'
        ),
        UNIQUE(public_id, user_id),
        FOREIGN KEY(user_id) REFERENCES users(user_id)
    );
CREATE INDEX idx_personal_places_owner_status
    ON personal_places(user_id, status, created_at, public_id)
    ;
CREATE TRIGGER trg_personal_places_no_delete
    BEFORE DELETE ON personal_places
    FOR EACH ROW
    BEGIN
        SELECT RAISE(ABORT, 'personal places use deactivation');
    END;
CREATE TABLE personal_place_entries (
        public_id TEXT PRIMARY KEY,
        user_id INTEGER NOT NULL,
        personal_place_id TEXT NOT NULL,
        occurred_at TEXT NOT NULL,
        purchase_amount_minor INTEGER CHECK(
            purchase_amount_minor IS NULL OR purchase_amount_minor >= 0
        ),
        received_income_minor INTEGER CHECK(
            received_income_minor IS NULL OR received_income_minor >= 0
        ),
        received_points INTEGER CHECK(
            received_points IS NULL OR received_points > 0
        ),
        currency TEXT CHECK(
            currency IS NULL OR (
                length(currency) = 3 AND currency = upper(currency)
            )
        ),
        note TEXT CHECK(note IS NULL OR length(note) <= 500),
        status TEXT NOT NULL CHECK(status IN ('active', 'inactive')),
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        CHECK(
            length(public_id) = 38
            AND substr(public_id, 1, 6) = 'entry_'
            AND substr(public_id, 7) NOT GLOB '*[^0-9a-f]*'
        ),
        CHECK(
            COALESCE(purchase_amount_minor, 0) > 0
            OR COALESCE(received_income_minor, 0) > 0
            OR COALESCE(received_points, 0) > 0
        ),
        CHECK(
            (
                purchase_amount_minor IS NULL
                AND received_income_minor IS NULL
                AND currency IS NULL
            )
            OR (
                (purchase_amount_minor IS NOT NULL OR received_income_minor IS NOT NULL)
                AND currency IS NOT NULL
            )
        ),
        FOREIGN KEY(user_id) REFERENCES users(user_id),
        FOREIGN KEY(personal_place_id, user_id)
            REFERENCES personal_places(public_id, user_id)
    );
CREATE INDEX idx_personal_place_entries_owner_status
    ON personal_place_entries(user_id, status, occurred_at, public_id)
    ;
CREATE INDEX idx_personal_place_entries_place
    ON personal_place_entries(
        user_id, personal_place_id, status, occurred_at, public_id
    )
    ;
CREATE TRIGGER trg_personal_place_entries_no_delete
    BEFORE DELETE ON personal_place_entries
    FOR EACH ROW
    BEGIN
        SELECT RAISE(ABORT, 'personal place entries use deactivation');
    END;
CREATE TABLE guide_shop_link_requests (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        guide_os_id TEXT NOT NULL,
        token_hash TEXT NOT NULL UNIQUE,
        audience TEXT NOT NULL,
        status TEXT NOT NULL CHECK(status IN ('issued', 'consumed', 'revoked')),
        created_at TEXT NOT NULL,
        expires_at TEXT NOT NULL,
        consumed_at TEXT,
        revoked_at TEXT
    );
CREATE INDEX idx_guide_shop_link_requests_guide
    ON guide_shop_link_requests(guide_os_id, audience)
    ;
CREATE TABLE guide_shop_link_exchanges (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        link_exchange_id TEXT NOT NULL UNIQUE,
        link_request_id INTEGER NOT NULL UNIQUE,
        guide_os_id TEXT NOT NULL,
        service_subject TEXT NOT NULL,
        guide_membership_ref TEXT NOT NULL,
        status TEXT NOT NULL CHECK(status IN (
            'awaiting_guide_confirmation', 'active', 'revoked',
            'expired', 'conflict'
        )),
        token_expires_at TEXT NOT NULL,
        exchange_expires_at TEXT NOT NULL,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        FOREIGN KEY(link_request_id) REFERENCES guide_shop_link_requests(id)
    );
CREATE INDEX idx_guide_shop_link_exchanges_scope
    ON guide_shop_link_exchanges(
        service_subject, guide_membership_ref, link_exchange_id
    )
    ;
CREATE TABLE guide_shop_link_exchange_evidence (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        link_exchange_id TEXT NOT NULL,
        status TEXT NOT NULL CHECK(status IN ('active', 'revoked', 'conflict')),
        evidence_ref TEXT NOT NULL UNIQUE,
        occurred_at TEXT NOT NULL,
        UNIQUE(link_exchange_id, status),
        FOREIGN KEY(link_exchange_id)
            REFERENCES guide_shop_link_exchanges(link_exchange_id)
    );
CREATE TRIGGER trg_guide_shop_link_exchanges_binding_immutable
    BEFORE UPDATE ON guide_shop_link_exchanges
    FOR EACH ROW
    WHEN
        NEW.id IS NOT OLD.id
        OR NEW.link_exchange_id IS NOT OLD.link_exchange_id
        OR NEW.link_request_id IS NOT OLD.link_request_id
        OR NEW.guide_os_id IS NOT OLD.guide_os_id
        OR NEW.service_subject IS NOT OLD.service_subject
        OR NEW.guide_membership_ref IS NOT OLD.guide_membership_ref
        OR NEW.token_expires_at IS NOT OLD.token_expires_at
        OR NEW.exchange_expires_at IS NOT OLD.exchange_expires_at
        OR NEW.created_at IS NOT OLD.created_at
    BEGIN
        SELECT RAISE(ABORT, 'link exchange binding is immutable');
    END;
CREATE TRIGGER trg_guide_shop_link_exchange_evidence_immutable
    BEFORE UPDATE ON guide_shop_link_exchange_evidence
    FOR EACH ROW
    BEGIN
        SELECT RAISE(ABORT, 'link exchange evidence is immutable');
    END;
CREATE TRIGGER trg_guide_shop_link_exchange_evidence_no_delete
    BEFORE DELETE ON guide_shop_link_exchange_evidence
    FOR EACH ROW
    BEGIN
        SELECT RAISE(ABORT, 'link exchange evidence is immutable');
    END;
CREATE TABLE guide_shop_link_jti_replay (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        jti_hash TEXT NOT NULL UNIQUE,
        claimed_at TEXT NOT NULL,
        retain_until TEXT NOT NULL
    );
CREATE TABLE guide_shop_lifecycle_jti_replay (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        jti_hash TEXT NOT NULL UNIQUE,
        claimed_at TEXT NOT NULL,
        retain_until TEXT NOT NULL
    );
CREATE TABLE guide_shop_navigation_tokens (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        token_hash TEXT NOT NULL UNIQUE,
        telegram_user_id INTEGER NOT NULL,
        route_kind TEXT NOT NULL,
        object_id TEXT,
        cursor TEXT,
        points_status TEXT,
        created_at TEXT NOT NULL,
        expires_at TEXT NOT NULL,
        consumed_at TEXT,
        revoked_at TEXT,
        status TEXT NOT NULL CHECK(status IN ('issued', 'consumed', 'revoked'))
    );
CREATE INDEX idx_guide_shop_navigation_user_status
    ON guide_shop_navigation_tokens(telegram_user_id, status)
    ;
CREATE TABLE guide_shop_event_inbox (
        event_id TEXT PRIMARY KEY,
        event_type TEXT NOT NULL,
        event_version TEXT NOT NULL,
        schema_version TEXT NOT NULL,
        occurred_at TEXT NOT NULL,
        producer TEXT NOT NULL,
        guide_os_id TEXT NOT NULL,
        subject_type TEXT NOT NULL,
        subject_id TEXT NOT NULL,
        aggregate_version INTEGER NOT NULL CHECK(aggregate_version >= 1),
        state TEXT NOT NULL CHECK(state IN (
            'pending', 'processing', 'delivered', 'stale', 'dead_letter'
        )),
        received_at TEXT NOT NULL,
        attempt_count INTEGER NOT NULL DEFAULT 0 CHECK(attempt_count >= 0),
        max_attempts INTEGER NOT NULL DEFAULT 5 CHECK(
            max_attempts >= 1 AND max_attempts <= 20
        ),
        next_attempt_at TEXT,
        last_attempt_at TEXT,
        terminal_at TEXT,
        CHECK(attempt_count <= max_attempts)
    );
CREATE INDEX idx_guide_shop_event_inbox_pending
    ON guide_shop_event_inbox(state, received_at, occurred_at, event_id)
    ;
CREATE INDEX idx_guide_shop_event_inbox_aggregate
    ON guide_shop_event_inbox(
        guide_os_id, subject_type, subject_id, aggregate_version
    )
    ;
CREATE TABLE guide_shop_event_watermarks (
        guide_os_id TEXT NOT NULL,
        subject_type TEXT NOT NULL,
        subject_id TEXT NOT NULL,
        highest_aggregate_version INTEGER NOT NULL CHECK(
            highest_aggregate_version >= 1
        ),
        event_id TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        PRIMARY KEY(guide_os_id, subject_type, subject_id),
        FOREIGN KEY(event_id) REFERENCES guide_shop_event_inbox(event_id)
    );
CREATE TRIGGER trg_guide_shop_event_inbox_content_immutable
    BEFORE UPDATE ON guide_shop_event_inbox
    FOR EACH ROW
    WHEN
        NEW.event_id IS NOT OLD.event_id
        OR NEW.event_type IS NOT OLD.event_type
        OR NEW.event_version IS NOT OLD.event_version
        OR NEW.schema_version IS NOT OLD.schema_version
        OR NEW.occurred_at IS NOT OLD.occurred_at
        OR NEW.producer IS NOT OLD.producer
        OR NEW.guide_os_id IS NOT OLD.guide_os_id
        OR NEW.subject_type IS NOT OLD.subject_type
        OR NEW.subject_id IS NOT OLD.subject_id
        OR NEW.aggregate_version IS NOT OLD.aggregate_version
        OR NEW.received_at IS NOT OLD.received_at
    BEGIN
        SELECT RAISE(ABORT, 'event inbox content is immutable');
    END;
CREATE TABLE guide_shop_event_checkpoints (
        guide_os_id TEXT PRIMARY KEY,
        cursor TEXT NOT NULL,
        generation INTEGER NOT NULL CHECK(generation >= 1),
        updated_at TEXT NOT NULL
    );
CREATE TABLE guide_operator_service_jti_replay (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        jti_hash TEXT NOT NULL UNIQUE,
        claimed_at TEXT NOT NULL,
        retain_until TEXT NOT NULL
    );
CREATE INDEX idx_go_service_jti_retain_until
    ON guide_operator_service_jti_replay(retain_until)
    ;
CREATE TABLE guide_operator_connections (
        connection_id TEXT PRIMARY KEY,
        guide_os_id TEXT NOT NULL,
        company_id TEXT NOT NULL,
        company_name TEXT NOT NULL,
        status TEXT NOT NULL CHECK(
            status IN ('invited', 'confirmed', 'declined', 'disconnected')
        ),
        invitation_expires_at TEXT NOT NULL,
        invited_at TEXT NOT NULL,
        decided_at TEXT,
        disconnected_at TEXT,
        invite_event_id TEXT NOT NULL UNIQUE,
        disconnect_event_id TEXT UNIQUE,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    );
CREATE INDEX idx_go_connections_guide_status
    ON guide_operator_connections(guide_os_id, status, invited_at)
    ;
CREATE TABLE guide_operator_connection_inbox (
        event_id TEXT PRIMARY KEY,
        connection_id TEXT NOT NULL,
        guide_os_id TEXT NOT NULL,
        event_type TEXT NOT NULL CHECK(
            event_type IN (
                'guide_connection.invited.v1',
                'guide_connection.disconnected.v1'
            )
        ),
        payload_hash TEXT NOT NULL,
        received_at TEXT NOT NULL,
        result_status TEXT NOT NULL CHECK(result_status IN ('applied', 'duplicate'))
    );
CREATE INDEX idx_go_connection_inbox_connection
    ON guide_operator_connection_inbox(connection_id, received_at)
    ;
CREATE TABLE guide_operator_connection_decisions (
        decision_event_id TEXT PRIMARY KEY,
        connection_id TEXT NOT NULL UNIQUE,
        guide_os_id TEXT NOT NULL,
        decision_type TEXT NOT NULL CHECK(decision_type IN ('confirm', 'decline')),
        decided_at TEXT NOT NULL,
        created_at TEXT NOT NULL
    );
CREATE TABLE guide_operator_calendar_grants (
        guide_os_id TEXT NOT NULL,
        company_id TEXT NOT NULL,
        month TEXT NOT NULL CHECK(length(month) = 7),
        connection_id TEXT NOT NULL,
        granted_at TEXT NOT NULL,
        revoked_at TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        PRIMARY KEY (guide_os_id, company_id, month),
        FOREIGN KEY (connection_id)
            REFERENCES guide_operator_connections(connection_id)
    );
CREATE TABLE guide_operator_calendar_full_access (
        guide_os_id TEXT NOT NULL,
        company_id TEXT NOT NULL,
        connection_id TEXT NOT NULL,
        from_month TEXT NOT NULL CHECK(length(from_month) = 7),
        granted_at TEXT NOT NULL,
        revoked_at TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        PRIMARY KEY (guide_os_id, company_id),
        FOREIGN KEY (connection_id)
            REFERENCES guide_operator_connections(connection_id)
    );
CREATE TABLE guide_operator_offer_inbox (
        event_id TEXT PRIMARY KEY,
        assignment_id TEXT NOT NULL,
        guide_os_id TEXT NOT NULL,
        payload_hash TEXT NOT NULL,
        received_at TEXT NOT NULL,
        result_status TEXT NOT NULL CHECK(result_status IN ('applied', 'duplicate'))
    );
CREATE INDEX idx_go_offer_inbox_assignment
    ON guide_operator_offer_inbox(assignment_id, received_at)
    ;
CREATE TABLE guide_operator_cancellation_inbox (
        event_id TEXT PRIMARY KEY,
        assignment_id TEXT NOT NULL,
        guide_os_id TEXT NOT NULL,
        version_number INTEGER NOT NULL CHECK(version_number >= 1),
        payload_hash TEXT NOT NULL,
        received_at TEXT NOT NULL,
        result_status TEXT NOT NULL CHECK(result_status IN ('applied', 'duplicate'))
    );
CREATE INDEX idx_go_cancellation_inbox_assignment
    ON guide_operator_cancellation_inbox(assignment_id, received_at)
    ;
CREATE TABLE guide_operator_assignment_lifecycle_inbox (
        event_id TEXT PRIMARY KEY,
        event_type TEXT NOT NULL CHECK(
            event_type IN ('assignment.withdrawn.v1', 'assignment.expired.v1')
        ),
        assignment_id TEXT NOT NULL,
        guide_os_id TEXT NOT NULL,
        payload_hash TEXT NOT NULL,
        received_at TEXT NOT NULL,
        result_status TEXT NOT NULL CHECK(result_status IN ('applied', 'duplicate'))
    );
CREATE INDEX idx_go_assignment_lifecycle_inbox_assignment
    ON guide_operator_assignment_lifecycle_inbox(assignment_id, received_at)
    ;
CREATE TABLE go_operator_projection_release (
        tour_id INTEGER PRIMARY KEY
    );
CREATE TABLE go_operator_projection_metadata_update (
        tour_id INTEGER PRIMARY KEY
    );
CREATE TABLE go_operator_projection_occupancy_update (
        tour_id INTEGER PRIMARY KEY
    );
CREATE TABLE guide_operator_projection_repair_inbox (
        repair_request_id TEXT PRIMARY KEY,
        assignment_id TEXT NOT NULL,
        guide_os_id TEXT NOT NULL,
        payload_hash TEXT NOT NULL,
        result_status TEXT NOT NULL CHECK(
            result_status IN ('applied', 'no-op', 'conflict')
        ),
        action TEXT NOT NULL CHECK(
            action IN ('recreate', 'repair_mismatch', 'release_stray', 'none')
        ),
        created_at TEXT NOT NULL
    );
CREATE INDEX idx_go_projection_repair_inbox_assignment
    ON guide_operator_projection_repair_inbox(assignment_id, created_at)
    ;
CREATE TABLE guide_operator_projection_repair_audits (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        repair_request_id TEXT NOT NULL,
        assignment_id TEXT NOT NULL,
        guide_os_id TEXT NOT NULL,
        action TEXT NOT NULL CHECK(
            action IN ('recreate', 'repair_mismatch', 'release_stray')
        ),
        result_status TEXT NOT NULL CHECK(result_status IN ('applied')),
        created_at TEXT NOT NULL
    );
CREATE INDEX idx_go_projection_repair_audits_assignment
    ON guide_operator_projection_repair_audits(assignment_id, created_at)
    ;
CREATE TABLE guide_operator_version_inbox (
        event_id TEXT PRIMARY KEY,
        assignment_id TEXT NOT NULL,
        guide_os_id TEXT NOT NULL,
        version_number INTEGER NOT NULL CHECK(version_number >= 2),
        payload_hash TEXT NOT NULL,
        received_at TEXT NOT NULL,
        result_status TEXT NOT NULL CHECK(result_status IN ('applied', 'duplicate'))
    );
CREATE INDEX idx_go_version_inbox_assignment
    ON guide_operator_version_inbox(assignment_id, received_at)
    ;
CREATE TABLE guide_operator_assignments (
        assignment_id TEXT PRIMARY KEY,
        guide_os_id TEXT NOT NULL,
        company_id TEXT NOT NULL,
        company_name TEXT NOT NULL,
        guide_connection_id TEXT NOT NULL,
        role TEXT NOT NULL,
        start_date TEXT NOT NULL,
        end_date TEXT NOT NULL,
        response_deadline TEXT,
        operator_message TEXT,
        status TEXT NOT NULL CHECK(
            status IN ('offered', 'accepted', 'declined', 'cancelled', 'withdrawn', 'expired')
        ),
        active_version_number INTEGER NOT NULL DEFAULT 1 CHECK(active_version_number >= 1),
        projection_tour_id INTEGER UNIQUE,
        offer_event_id TEXT NOT NULL UNIQUE,
        offered_at TEXT NOT NULL,
        decided_at TEXT,
        cancelled_at TEXT,
        cancellation_event_id TEXT UNIQUE,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        active_version_unread INTEGER NOT NULL DEFAULT 0
            CHECK(active_version_unread IN (0, 1)),
        pending_critical_version_number INTEGER
            CHECK(
                pending_critical_version_number IS NULL
                OR pending_critical_version_number >= 2
            ), projection_mode TEXT NOT NULL DEFAULT 'legacy_range' CHECK(projection_mode IN ('legacy_range','explicit_days')), operator_tour_id TEXT,
        CHECK(start_date <= end_date),
        FOREIGN KEY(projection_tour_id) REFERENCES tours(id)
    );
CREATE INDEX idx_go_assignments_guide_status
    ON guide_operator_assignments(guide_os_id, status, start_date)
    ;
CREATE TABLE guide_operator_assignment_versions (
        assignment_id TEXT NOT NULL,
        version_number INTEGER NOT NULL CHECK(version_number >= 1),
        severity TEXT NOT NULL CHECK(severity IN ('initial', 'ordinary', 'critical')),
        working_package_json TEXT NOT NULL,
        published_at TEXT NOT NULL,
        change_summary_json TEXT,
        source_event_id TEXT,
        PRIMARY KEY(assignment_id, version_number),
        FOREIGN KEY(assignment_id) REFERENCES guide_operator_assignments(assignment_id)
    );
CREATE UNIQUE INDEX idx_go_daily_assignment_identity
        ON guide_operator_assignments(assignment_id,company_id,guide_os_id,operator_tour_id)
    ;
CREATE TABLE guide_operator_daily_projections (
            source_service TEXT NOT NULL CHECK(source_service='guide_operator'),
            company_id TEXT NOT NULL,
            assignment_id TEXT NOT NULL,
            guide_os_id TEXT NOT NULL,
            operator_tour_id TEXT NOT NULL,
            tour_day_id TEXT NOT NULL,
            calendar_date TEXT NOT NULL,
            active_version_number INTEGER NOT NULL CHECK(active_version_number>=1),
            projection_tour_id INTEGER NOT NULL UNIQUE REFERENCES tours(id),
            PRIMARY KEY(source_service,company_id,assignment_id,tour_day_id),
            UNIQUE(assignment_id,calendar_date),
            FOREIGN KEY(assignment_id,company_id,guide_os_id,operator_tour_id)
                REFERENCES guide_operator_assignments
                    (assignment_id,company_id,guide_os_id,operator_tour_id)
        );
CREATE TABLE guide_operator_remuneration_versions (
            assignment_id TEXT NOT NULL,
            version_number INTEGER NOT NULL CHECK(version_number>=1),
            source_service TEXT NOT NULL CHECK(source_service='guide_operator'),
            company_id TEXT NOT NULL,
            guide_os_id TEXT NOT NULL,
            operator_tour_id TEXT NOT NULL,
            schema_version TEXT NOT NULL CHECK(schema_version='assignment.remuneration.v1'),
            currency TEXT NOT NULL CHECK(currency='USD'),
            scale INTEGER NOT NULL CHECK(typeof(scale)='integer' AND scale=0),
            default_daily_usd INTEGER CHECK(default_daily_usd IS NULL OR
                (typeof(default_daily_usd)='integer' AND default_daily_usd BETWEEN 0 AND 9007199254740991)),
            known_total_usd INTEGER NOT NULL CHECK(typeof(known_total_usd)='integer'
                AND known_total_usd BETWEEN 0 AND 9007199254740991),
            unknown_day_count INTEGER NOT NULL CHECK(unknown_day_count>=0),
            agreed_at TEXT NOT NULL,
            PRIMARY KEY(assignment_id,version_number),
            FOREIGN KEY(assignment_id,version_number)
                REFERENCES guide_operator_assignment_versions(assignment_id,version_number),
            FOREIGN KEY(assignment_id,company_id,guide_os_id,operator_tour_id)
                REFERENCES guide_operator_assignments(assignment_id,company_id,guide_os_id,operator_tour_id)
        );
CREATE TABLE guide_operator_remuneration_days (
            assignment_id TEXT NOT NULL,
            tour_day_id TEXT NOT NULL,
            version_number INTEGER NOT NULL,
            calendar_date TEXT NOT NULL,
            amount_usd INTEGER CHECK(amount_usd IS NULL OR
                (typeof(amount_usd)='integer' AND amount_usd BETWEEN 0 AND 9007199254740991)),
            source TEXT NOT NULL CHECK(source IN ('default','manual')),
            PRIMARY KEY(assignment_id,tour_day_id,version_number),
            UNIQUE(assignment_id,version_number,calendar_date),
            FOREIGN KEY(assignment_id,version_number)
                REFERENCES guide_operator_remuneration_versions(assignment_id,version_number)
        );
CREATE TABLE guide_operator_remuneration_effective (
            source_service TEXT NOT NULL CHECK(source_service='guide_operator'),
            company_id TEXT NOT NULL,
            assignment_id TEXT NOT NULL,
            guide_os_id TEXT NOT NULL,
            operator_tour_id TEXT NOT NULL,
            tour_day_id TEXT NOT NULL,
            last_agreed_version_number INTEGER NOT NULL,
            effective_version_number INTEGER,
            state TEXT NOT NULL CHECK(state IN ('active','removed','cancelled')),
            updated_at TEXT NOT NULL,
            PRIMARY KEY(source_service,company_id,assignment_id,tour_day_id),
            CHECK((state='active' AND effective_version_number IS NOT NULL
                    AND effective_version_number=last_agreed_version_number)
                OR (state IN ('removed','cancelled') AND effective_version_number IS NULL)),
            FOREIGN KEY(assignment_id,tour_day_id,last_agreed_version_number)
                REFERENCES guide_operator_remuneration_days(assignment_id,tour_day_id,version_number),
            FOREIGN KEY(assignment_id,company_id,guide_os_id,operator_tour_id)
                REFERENCES guide_operator_assignments(assignment_id,company_id,guide_os_id,operator_tour_id)
        );
CREATE TRIGGER trg_guide_operator_remuneration_versions_immutable_update
                BEFORE UPDATE ON guide_operator_remuneration_versions
                BEGIN SELECT RAISE(ABORT,'agreed remuneration history is immutable'); END;
CREATE TRIGGER trg_guide_operator_remuneration_versions_immutable_delete
                BEFORE DELETE ON guide_operator_remuneration_versions
                BEGIN SELECT RAISE(ABORT,'agreed remuneration history is immutable'); END;
CREATE TRIGGER trg_guide_operator_remuneration_days_immutable_update
                BEFORE UPDATE ON guide_operator_remuneration_days
                BEGIN SELECT RAISE(ABORT,'agreed remuneration history is immutable'); END;
CREATE TRIGGER trg_guide_operator_remuneration_days_immutable_delete
                BEFORE DELETE ON guide_operator_remuneration_days
                BEGIN SELECT RAISE(ABORT,'agreed remuneration history is immutable'); END;
CREATE TABLE guide_operator_daily_operation_inbox (
            event_id TEXT PRIMARY KEY,
            assignment_id TEXT NOT NULL REFERENCES guide_operator_assignments(assignment_id),
            payload_hash TEXT NOT NULL,
            result_json TEXT NOT NULL
        );
CREATE TRIGGER trg_go_explicit_identity_immutable
        BEFORE UPDATE ON guide_operator_assignments
        WHEN OLD.projection_mode='explicit_days' AND (
            NEW.projection_mode IS NOT OLD.projection_mode OR
            NEW.operator_tour_id IS NOT OLD.operator_tour_id OR
            NEW.company_id IS NOT OLD.company_id OR NEW.guide_os_id IS NOT OLD.guide_os_id OR
            NEW.projection_tour_id IS NOT NULL OR NEW.operator_tour_id IS NULL)
        BEGIN SELECT RAISE(ABORT,'explicit assignment identity is immutable'); END;
CREATE TRIGGER trg_go_explicit_insert_identity
        BEFORE INSERT ON guide_operator_assignments
        WHEN NEW.projection_mode='explicit_days' AND
             (NEW.operator_tour_id IS NULL OR NEW.projection_tour_id IS NOT NULL)
        BEGIN SELECT RAISE(ABORT,'explicit assignment requires daily identity'); END;
CREATE UNIQUE INDEX idx_go_assignment_versions_source_event
    ON guide_operator_assignment_versions(source_event_id)
    WHERE source_event_id IS NOT NULL
    ;
CREATE TABLE guide_operator_assignment_decisions (
        decision_event_id TEXT PRIMARY KEY,
        assignment_id TEXT NOT NULL UNIQUE,
        guide_os_id TEXT NOT NULL,
        decision_type TEXT NOT NULL CHECK(decision_type IN ('accept', 'decline')),
        version_number INTEGER NOT NULL CHECK(version_number >= 1),
        decided_at TEXT NOT NULL,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY(assignment_id) REFERENCES guide_operator_assignments(assignment_id)
    );
CREATE TABLE guide_operator_version_acknowledgements (
        decision_event_id TEXT PRIMARY KEY,
        assignment_id TEXT NOT NULL,
        guide_os_id TEXT NOT NULL,
        version_number INTEGER NOT NULL CHECK(version_number >= 1),
        acknowledged_at TEXT NOT NULL,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        UNIQUE(assignment_id, version_number),
        FOREIGN KEY(assignment_id) REFERENCES guide_operator_assignments(assignment_id)
    );
CREATE INDEX idx_go_version_ack_guide
    ON guide_operator_version_acknowledgements(guide_os_id, assignment_id)
    ;
CREATE TABLE guide_operator_critical_version_decisions (
        decision_event_id TEXT PRIMARY KEY,
        assignment_id TEXT NOT NULL,
        guide_os_id TEXT NOT NULL,
        version_number INTEGER NOT NULL CHECK(version_number >= 2),
        decision_type TEXT NOT NULL
            CHECK(decision_type IN ('confirm_critical', 'reject_critical')),
        decided_at TEXT NOT NULL,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        UNIQUE(assignment_id, version_number),
        FOREIGN KEY(assignment_id) REFERENCES guide_operator_assignments(assignment_id)
    );
CREATE INDEX idx_go_critical_version_decisions_guide
    ON guide_operator_critical_version_decisions(guide_os_id, assignment_id)
    ;
CREATE TABLE guide_operator_day_cancellations (
            event_id TEXT PRIMARY KEY,
            assignment_id TEXT NOT NULL REFERENCES guide_operator_assignments(assignment_id),
            guide_os_id TEXT NOT NULL,
            actor TEXT NOT NULL CHECK(actor IN ('guide','operator')),
            reason TEXT NOT NULL,
            whole INTEGER NOT NULL CHECK(whole IN (0,1)),
            base_version_number INTEGER NOT NULL CHECK(base_version_number>=1),
            days_json TEXT NOT NULL,
            cancelled_at TEXT NOT NULL,
            payload_hash TEXT NOT NULL,
            applied INTEGER NOT NULL CHECK(applied IN (0,1))
        );
CREATE INDEX idx_go_day_cancellations_assignment
        ON guide_operator_day_cancellations(assignment_id)
    ;
CREATE TABLE guide_operator_outbox (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        event_id TEXT NOT NULL UNIQUE,
        event_type TEXT NOT NULL,
        aggregate_type TEXT NOT NULL,
        aggregate_id TEXT NOT NULL,
        guide_os_id TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        delivered_at TEXT,
        attempt_count INTEGER NOT NULL DEFAULT 0 CHECK(attempt_count >= 0),
        next_attempt_at TEXT,
        last_error_code TEXT
    );
CREATE INDEX idx_go_outbox_pending
    ON guide_operator_outbox(delivered_at, created_at, id)
    ;
CREATE TABLE guide_operator_guide_notifications (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        source_event_id TEXT NOT NULL UNIQUE,
        guide_os_id TEXT NOT NULL,
        notification_type TEXT NOT NULL CHECK(
            notification_type IN (
                'connection_invitation',
                'assignment_offer',
                'ordinary_version_change',
                'critical_confirmation_required',
                'assignment_cancellation',
                'connection_disconnection'
            )
        ),
        company_name TEXT NOT NULL,
        connection_id TEXT,
        assignment_id TEXT,
        version_number INTEGER CHECK(
            version_number IS NULL OR version_number >= 1
        ),
        deep_link_target TEXT NOT NULL,
        created_at TEXT NOT NULL,
        delivery_status TEXT NOT NULL DEFAULT 'pending' CHECK(
            delivery_status IN ('pending', 'delivered', 'failed')
        ),
        delivered_at TEXT,
        failed_at TEXT,
        attempt_count INTEGER NOT NULL DEFAULT 0 CHECK(attempt_count >= 0),
        last_error_code TEXT,
        next_attempt_at TEXT,
        CHECK (
            (
                notification_type IN (
                    'connection_invitation',
                    'connection_disconnection'
                )
                AND connection_id IS NOT NULL
                AND assignment_id IS NULL
                AND version_number IS NULL
            )
            OR
            (
                notification_type IN (
                    'assignment_offer',
                    'ordinary_version_change',
                    'critical_confirmation_required',
                    'assignment_cancellation'
                )
                AND assignment_id IS NOT NULL
                AND connection_id IS NULL
                AND version_number IS NOT NULL
                AND version_number >= 1
            )
        )
    );
CREATE INDEX idx_go_guide_notifications_guide_created
    ON guide_operator_guide_notifications(guide_os_id, created_at, id)
    ;
CREATE INDEX idx_go_guide_notifications_pending
    ON guide_operator_guide_notifications(delivery_status, created_at, id)
    ;
CREATE TRIGGER trg_tours_operator_managed_no_update
    BEFORE UPDATE ON tours
    FOR EACH ROW
    WHEN OLD.source = 'guide_operator'
     AND NOT (
         (
             EXISTS (
                 SELECT 1 FROM go_operator_projection_metadata_update
                 WHERE tour_id = OLD.id
             )
             AND NEW.user_id = OLD.user_id
             AND NEW.start_date = OLD.start_date
             AND NEW.end_date = OLD.end_date
             AND NEW.status = OLD.status
             AND NEW.entry_type = OLD.entry_type
             AND NEW.source = OLD.source
             AND NEW.income IS OLD.income
             AND NEW.payment_status IS OLD.payment_status
             AND NEW.note IS OLD.note
             AND NEW.tour_group_id IS OLD.tour_group_id
             AND NEW.start_time IS OLD.start_time
             AND NEW.end_time IS OLD.end_time
         )
         OR (
             EXISTS (
                 SELECT 1 FROM go_operator_projection_occupancy_update
                 WHERE tour_id = OLD.id
             )
             AND NEW.user_id = OLD.user_id
             AND NEW.status = OLD.status
             AND NEW.entry_type = OLD.entry_type
             AND NEW.source = OLD.source
             AND NEW.income IS OLD.income
             AND NEW.payment_status IS OLD.payment_status
             AND NEW.note IS OLD.note
             AND NEW.tour_group_id IS OLD.tour_group_id
             AND NEW.start_time IS OLD.start_time
             AND NEW.end_time IS OLD.end_time
         )
     )
    BEGIN
        SELECT RAISE(ABORT, 'operator-managed calendar entry is protected');
    END;
CREATE TRIGGER trg_tours_operator_managed_no_delete
    BEFORE DELETE ON tours
    FOR EACH ROW
    WHEN OLD.source = 'guide_operator'
     AND NOT EXISTS (
         SELECT 1 FROM go_operator_projection_release WHERE tour_id = OLD.id
     )
    BEGIN
        SELECT RAISE(ABORT, 'operator-managed calendar entry is protected');
    END;
CREATE TABLE events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER,
        event_name TEXT NOT NULL,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP
    );
CREATE INDEX idx_events_created_at
    ON events(created_at)
    ;
CREATE INDEX idx_events_user_created_at
    ON events(user_id, created_at)
    ;
CREATE INDEX idx_events_name_created_at
    ON events(event_name, created_at)
    ;
CREATE TABLE miniapp_idempotency (
        user_id INTEGER NOT NULL,
        endpoint TEXT NOT NULL,
        idempotency_key TEXT NOT NULL,
        body_hash TEXT NOT NULL,
        status_code INTEGER NOT NULL,
        response_body TEXT NOT NULL,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY (user_id, endpoint, idempotency_key)
    );
CREATE TABLE miniapp_sessions (
        token_hash TEXT PRIMARY KEY,
        user_id INTEGER NOT NULL,
        expires_at TEXT NOT NULL,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP
    );
CREATE INDEX idx_miniapp_sessions_user_id
    ON miniapp_sessions(user_id)
    ;
