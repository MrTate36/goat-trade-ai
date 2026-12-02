-- GOAT Trade AI schema (PostgreSQL). Generated from app/models.py; the app also creates it on startup.

CREATE TABLE users (
	id VARCHAR(32) NOT NULL, 
	email VARCHAR(255) NOT NULL, 
	password_hash VARCHAR(255) NOT NULL, 
	totp_secret_enc TEXT, 
	totp_enabled BOOLEAN NOT NULL, 
	failed_logins INTEGER NOT NULL, 
	locked_until TIMESTAMP WITH TIME ZONE, 
	created_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	PRIMARY KEY (id)
);

CREATE UNIQUE INDEX ix_users_email ON users (email);

CREATE TABLE audit_log (
	id SERIAL NOT NULL, 
	ts TIMESTAMP WITH TIME ZONE NOT NULL, 
	user_id VARCHAR(32), 
	actor VARCHAR(32) NOT NULL, 
	action VARCHAR(64) NOT NULL, 
	entity VARCHAR(64), 
	payload JSON NOT NULL, 
	prev_hash VARCHAR(64) NOT NULL, 
	hash VARCHAR(64) NOT NULL, 
	PRIMARY KEY (id)
);

CREATE INDEX ix_audit_log_ts ON audit_log (ts);

CREATE INDEX ix_audit_log_user_id ON audit_log (user_id);

CREATE INDEX ix_audit_log_action ON audit_log (action);

CREATE TABLE economic_events (
	id VARCHAR(32) NOT NULL, 
	ts TIMESTAMP WITH TIME ZONE NOT NULL, 
	title VARCHAR(255) NOT NULL, 
	country VARCHAR(8) NOT NULL, 
	impact VARCHAR(8) NOT NULL, 
	category VARCHAR(32) NOT NULL, 
	symbols JSON NOT NULL, 
	source VARCHAR(64) NOT NULL, 
	created_by VARCHAR(32), 
	PRIMARY KEY (id)
);

CREATE INDEX ix_economic_events_ts ON economic_events (ts);

CREATE TABLE strategy_configs (
	name VARCHAR(64) NOT NULL, 
	enabled BOOLEAN NOT NULL, 
	params JSON NOT NULL, 
	version INTEGER NOT NULL, 
	updated_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	PRIMARY KEY (name)
);

CREATE TABLE strategy_change_proposals (
	id VARCHAR(32) NOT NULL, 
	strategy VARCHAR(64) NOT NULL, 
	current_params JSON NOT NULL, 
	proposed_params JSON NOT NULL, 
	evidence JSON NOT NULL, 
	rationale TEXT NOT NULL, 
	status VARCHAR(16) NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	decided_at TIMESTAMP WITH TIME ZONE, 
	decided_by VARCHAR(32), 
	PRIMARY KEY (id)
);

CREATE TABLE backtest_runs (
	id VARCHAR(32) NOT NULL, 
	symbol VARCHAR(32) NOT NULL, 
	timeframe VARCHAR(8) NOT NULL, 
	strategy VARCHAR(64) NOT NULL, 
	params JSON NOT NULL, 
	data_source VARCHAR(32) NOT NULL, 
	metrics JSON NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	PRIMARY KEY (id)
);

CREATE INDEX ix_backtest_runs_strategy ON backtest_runs (strategy);

CREATE INDEX ix_backtest_runs_symbol ON backtest_runs (symbol);

CREATE TABLE user_settings (
	user_id VARCHAR(32) NOT NULL, 
	mode VARCHAR(8) NOT NULL, 
	live_enabled_at TIMESTAMP WITH TIME ZONE, 
	kill_switch BOOLEAN NOT NULL, 
	kill_switch_reason TEXT, 
	trading_halted BOOLEAN NOT NULL, 
	halt_reason TEXT, 
	approved_markets JSON NOT NULL, 
	watchlist JSON NOT NULL, 
	timeframes JSON NOT NULL, 
	require_totp_for_paper_approval BOOLEAN NOT NULL, 
	data_source VARCHAR(16) NOT NULL, 
	paper_broker VARCHAR(16) NOT NULL, 
	risk_config JSON NOT NULL, 
	risk_config_version INTEGER NOT NULL, 
	updated_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	PRIMARY KEY (user_id), 
	FOREIGN KEY(user_id) REFERENCES users (id)
);

CREATE TABLE broker_credentials (
	id VARCHAR(32) NOT NULL, 
	user_id VARCHAR(32) NOT NULL, 
	broker VARCHAR(32) NOT NULL, 
	environment VARCHAR(8) NOT NULL, 
	key_id_enc TEXT NOT NULL, 
	secret_enc TEXT NOT NULL, 
	extra_enc TEXT, 
	key_hint VARCHAR(16) NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	PRIMARY KEY (id), 
	UNIQUE (user_id, broker, environment), 
	FOREIGN KEY(user_id) REFERENCES users (id)
);

CREATE INDEX ix_broker_credentials_user_id ON broker_credentials (user_id);

CREATE TABLE paper_accounts (
	user_id VARCHAR(32) NOT NULL, 
	starting_cash FLOAT NOT NULL, 
	cash FLOAT NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	PRIMARY KEY (user_id), 
	FOREIGN KEY(user_id) REFERENCES users (id)
);

CREATE TABLE trade_proposals (
	id VARCHAR(32) NOT NULL, 
	user_id VARCHAR(32) NOT NULL, 
	parent_id VARCHAR(32), 
	version INTEGER NOT NULL, 
	mode VARCHAR(8) NOT NULL, 
	symbol VARCHAR(32) NOT NULL, 
	asset_class VARCHAR(16) NOT NULL, 
	timeframe VARCHAR(8) NOT NULL, 
	side VARCHAR(4) NOT NULL, 
	order_type VARCHAR(12) NOT NULL, 
	quantity FLOAT NOT NULL, 
	entry_price FLOAT NOT NULL, 
	stop_loss FLOAT NOT NULL, 
	take_profits JSON NOT NULL, 
	tp_allocation JSON NOT NULL, 
	est_costs FLOAT NOT NULL, 
	analysis JSON NOT NULL, 
	explanation TEXT, 
	quality_score INTEGER NOT NULL, 
	terms_hash VARCHAR(64) NOT NULL, 
	status VARCHAR(24) NOT NULL, 
	status_reason TEXT, 
	expires_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	decided_at TIMESTAMP WITH TIME ZONE, 
	created_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	dedupe_key VARCHAR(128) NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(user_id) REFERENCES users (id)
);

CREATE INDEX ix_trade_proposals_status ON trade_proposals (status);

CREATE INDEX ix_trade_proposals_user_id ON trade_proposals (user_id);

CREATE INDEX ix_trade_proposals_symbol ON trade_proposals (symbol);

CREATE INDEX ix_prop_user_status ON trade_proposals (user_id, status);

CREATE INDEX ix_trade_proposals_terms_hash ON trade_proposals (terms_hash);

CREATE INDEX ix_trade_proposals_dedupe_key ON trade_proposals (dedupe_key);

CREATE TABLE positions (
	id VARCHAR(32) NOT NULL, 
	user_id VARCHAR(32) NOT NULL, 
	proposal_id VARCHAR(32), 
	mode VARCHAR(8) NOT NULL, 
	symbol VARCHAR(32) NOT NULL, 
	asset_class VARCHAR(16) NOT NULL, 
	side VARCHAR(5) NOT NULL, 
	quantity FLOAT NOT NULL, 
	initial_quantity FLOAT NOT NULL, 
	avg_entry FLOAT NOT NULL, 
	stop_loss FLOAT, 
	take_profits JSON NOT NULL, 
	tp_allocation JSON NOT NULL, 
	tp_filled JSON NOT NULL, 
	realized_pnl FLOAT NOT NULL, 
	fees FLOAT NOT NULL, 
	risk_amount FLOAT NOT NULL, 
	status VARCHAR(10) NOT NULL, 
	opened_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	closed_at TIMESTAMP WITH TIME ZONE, 
	exit_reason VARCHAR(32), 
	strategy VARCHAR(64), 
	broker VARCHAR(32) NOT NULL, 
	managed_by VARCHAR(8) NOT NULL, 
	leg_client_ids JSON NOT NULL, 
	booked_legs JSON NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(user_id) REFERENCES users (id)
);

CREATE INDEX ix_positions_user_id ON positions (user_id);

CREATE TABLE notifications (
	id VARCHAR(32) NOT NULL, 
	user_id VARCHAR(32) NOT NULL, 
	kind VARCHAR(32) NOT NULL, 
	title VARCHAR(255) NOT NULL, 
	body TEXT NOT NULL, 
	link VARCHAR(255), 
	read BOOLEAN NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(user_id) REFERENCES users (id)
);

CREATE INDEX ix_notifications_user_id ON notifications (user_id);

CREATE INDEX ix_notifications_created_at ON notifications (created_at);

CREATE TABLE notification_channels (
	id VARCHAR(32) NOT NULL, 
	user_id VARCHAR(32) NOT NULL, 
	channel VARCHAR(16) NOT NULL, 
	config_enc TEXT NOT NULL, 
	enabled BOOLEAN NOT NULL, 
	PRIMARY KEY (id), 
	UNIQUE (user_id, channel), 
	FOREIGN KEY(user_id) REFERENCES users (id)
);

CREATE INDEX ix_notification_channels_user_id ON notification_channels (user_id);

CREATE TABLE pnl_events (
	id VARCHAR(32) NOT NULL, 
	user_id VARCHAR(32) NOT NULL, 
	mode VARCHAR(8) NOT NULL, 
	position_id VARCHAR(32) NOT NULL, 
	symbol VARCHAR(32) NOT NULL, 
	amount FLOAT NOT NULL, 
	kind VARCHAR(16) NOT NULL, 
	ts TIMESTAMP WITH TIME ZONE NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(user_id) REFERENCES users (id)
);

CREATE INDEX ix_pnl_events_ts ON pnl_events (ts);

CREATE INDEX ix_pnl_events_position_id ON pnl_events (position_id);

CREATE INDEX ix_pnl_events_user_id ON pnl_events (user_id);

CREATE TABLE equity_marks (
	id SERIAL NOT NULL, 
	user_id VARCHAR(32) NOT NULL, 
	mode VARCHAR(8) NOT NULL, 
	period_key VARCHAR(16) NOT NULL, 
	equity FLOAT NOT NULL, 
	PRIMARY KEY (id), 
	UNIQUE (user_id, mode, period_key), 
	FOREIGN KEY(user_id) REFERENCES users (id)
);

CREATE INDEX ix_equity_marks_user_id ON equity_marks (user_id);

CREATE TABLE approval_grants (
	id VARCHAR(32) NOT NULL, 
	proposal_id VARCHAR(32) NOT NULL, 
	user_id VARCHAR(32) NOT NULL, 
	token_hash VARCHAR(64) NOT NULL, 
	terms_hash VARCHAR(64) NOT NULL, 
	expires_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	used_at TIMESTAMP WITH TIME ZONE, 
	created_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	client_ip VARCHAR(64), 
	totp_verified BOOLEAN NOT NULL, 
	PRIMARY KEY (id), 
	UNIQUE (proposal_id), 
	FOREIGN KEY(proposal_id) REFERENCES trade_proposals (id), 
	FOREIGN KEY(user_id) REFERENCES users (id), 
	UNIQUE (token_hash)
);

CREATE TABLE orders (
	id VARCHAR(32) NOT NULL, 
	user_id VARCHAR(32) NOT NULL, 
	proposal_id VARCHAR(32), 
	position_id VARCHAR(32), 
	client_order_id VARCHAR(64) NOT NULL, 
	broker VARCHAR(32) NOT NULL, 
	broker_order_id VARCHAR(64), 
	mode VARCHAR(8) NOT NULL, 
	role VARCHAR(12) NOT NULL, 
	symbol VARCHAR(32) NOT NULL, 
	side VARCHAR(4) NOT NULL, 
	order_type VARCHAR(12) NOT NULL, 
	quantity FLOAT NOT NULL, 
	limit_price FLOAT, 
	stop_price FLOAT, 
	filled_qty FLOAT NOT NULL, 
	avg_fill_price FLOAT, 
	fees FLOAT NOT NULL, 
	status VARCHAR(20) NOT NULL, 
	error TEXT, 
	child_client_ids JSON NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	updated_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(user_id) REFERENCES users (id), 
	FOREIGN KEY(proposal_id) REFERENCES trade_proposals (id), 
	UNIQUE (client_order_id)
);

CREATE INDEX ix_orders_proposal_id ON orders (proposal_id);

CREATE INDEX ix_orders_user_id ON orders (user_id);

CREATE INDEX ix_orders_position_id ON orders (position_id);
