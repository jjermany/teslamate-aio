-- The parts of TeslaMate's schema (4.x) the add-on reads.
CREATE TABLE cars (id serial PRIMARY KEY, vin text, name text);
CREATE TABLE positions (id serial PRIMARY KEY, latitude numeric(8,6), longitude numeric(9,6));
CREATE TABLE addresses (id serial PRIMARY KEY, name varchar(255), road varchar(255), city varchar(255),
  state varchar(255), display_name varchar(512));
CREATE TABLE geofences (id serial PRIMARY KEY, name varchar(255), billing_type text DEFAULT 'per_kwh',
  cost_per_unit numeric(9,4), session_fee numeric(14,2));
CREATE TABLE charging_processes (id serial PRIMARY KEY, car_id int, position_id int, address_id int, geofence_id int,
  start_date timestamp, end_date timestamp, charge_energy_added numeric(8,2), charge_energy_used numeric(8,2),
  duration_min smallint, cost numeric(14,2));
CREATE TABLE charges (id serial PRIMARY KEY, charging_process_id int, date timestamp, charger_power smallint,
  fast_charger_present boolean, fast_charger_brand varchar(255), fast_charger_type varchar(255));
