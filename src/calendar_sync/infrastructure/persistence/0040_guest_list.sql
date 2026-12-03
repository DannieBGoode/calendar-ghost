ALTER TABLE sync_rules ADD COLUMN include_guest_list INTEGER NOT NULL DEFAULT 0
    CHECK (include_guest_list IN (0, 1));
