CREATE TABLE bike_status_collections (
    collection_id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    collected_at TIMESTAMPTZ NOT NULL,
    feed_last_updated TIMESTAMPTZ NOT NULL, --last_updated is when Divvy last updated the data, collected_at is when we asked Divvy
    gbfs_version TEXT NOT NULL,
    bike_count INTEGER NOT NULL

);

CREATE TABLE bike_status (
    collection_id BIGINT NOT NULL
        REFERENCES bike_status_collections(collection_id),
        
    bike_id TEXT NOT NULL,
    lat DOUBLE PRECISION NOT NULL,
    lon DOUBLE PRECISION NOT NULL,
    is_reserved BOOLEAN,
    is_disabled BOOLEAN,
    current_range_meters DOUBLE PRECISION,
    vehicle_type_id TEXT NOT NULL,
    PRIMARY KEY (collection_id, bike_id)
);

