"""Publish small invalidations only when the transaction commits."""
from alembic import op

revision = "20261223_0098"
down_revision = "20261223_0097"
branch_labels = None
depends_on = None

# Only describe changes relevant to the UI. Analytics counters updated on GET
# must never trigger another catalog fetch.
TABLES = {
    "orders": ("orders", "status,payment_status,final_price,fulfilling_store_id,delivery_time_slot_id,delivery_date,sync_status,comment,internal_comment,cancel_reason,items_count,customer_phone,customer_name,payment_method,delivery_price"),
    "order_items": ("orders", ""),
    "payments": ("orders", "status,refund_status,amount"),
    "refunds": ("orders", "status,amount"),
    "feedbacks": ("support", "status"),
    "feedback_replies": ("support", ""),
    "notifications": ("notifications", "is_read"),
    "loyalty_transactions": ("loyalty", ""),
    "loyalty_accounts": ("loyalty", "balance"),
    "cart_items": ("cart", "quantity,price"),
    "carts": ("cart", "promo_code_id"),
    "favorites": ("favorites", "product_id"),
    "addresses": ("addresses", ""),
    "users": ("account", "name,phone,email,is_blocked,is_active,is_deleted,role,assigned_pickup_point_id,marketing_consent"),
    "products": ("catalog", "price,old_price,name,slug,category_id,is_active,is_deleted,is_available,preview_image_url,stock_quantity,reserved_quantity,description,min_quantity,quantity_step,unit,product_type,food_info,is_halal,search_keywords,low_stock_threshold"),
    "product_stocks": ("catalog", "price,old_price,stock_quantity,reserved_quantity"),
    "categories": ("catalog", ""),
    "product_images": ("catalog", ""),
    "discounts": ("catalog", ""),
    "discount_products": ("catalog", ""),
    "discount_categories": ("catalog", ""),
    "product_reviews": ("reviews", ""),
    "promo_codes": ("coupons", ""),
    "banners": ("banners", ""),
    "store_settings": ("settings", ""),
    "delivery_settings": ("delivery", ""),
    "delivery_time_slots": ("delivery", ""),
    "pickup_points": ("delivery", ""),
    "delivery_zones": ("delivery", ""),
    "notification_settings": ("staff-settings", ""),
    "push_devices": ("staff-settings", "allowed"),
    "push_jobs": ("staff-settings", "status"),
    "push_subscriptions": ("staff-settings", "is_active"),
    "push_policy": ("staff-settings", ""),
    "uploads": ("uploads", "is_deleted"),
    "integration_logs": ("integration", ""),
    "integration_jobs": ("integration", ""),
}


def upgrade():
    op.execute("""CREATE FUNCTION grocery_live_event() RETURNS trigger LANGUAGE plpgsql AS $$
    DECLARE
      topic text := TG_ARGV[0];
      uid bigint;
      branch bigint;
      row_data record;
    BEGIN
      IF TG_OP='UPDATE' AND to_jsonb(OLD) - 'updated_date' = to_jsonb(NEW) - 'updated_date' THEN
        RETURN NULL;
      END IF;
      IF TG_OP='DELETE' THEN row_data:=OLD; ELSE row_data:=NEW; END IF;
      IF TG_TABLE_NAME='orders' THEN
        uid:=row_data.user_id;
        branch:=row_data.fulfilling_store_id;
        IF TG_OP='UPDATE' AND OLD.fulfilling_store_id IS DISTINCT FROM branch THEN
          PERFORM pg_notify('grocery_live', json_build_array(topic,uid,OLD.fulfilling_store_id)::text);
        END IF;
      ELSIF TG_TABLE_NAME IN ('payments','order_items') THEN
        SELECT user_id,fulfilling_store_id INTO uid,branch FROM orders WHERE id=row_data.order_id;
      ELSIF TG_TABLE_NAME='refunds' THEN
        SELECT o.user_id,o.fulfilling_store_id INTO uid,branch
          FROM payments p JOIN orders o ON o.id=p.order_id WHERE p.id=row_data.payment_id;
      ELSIF TG_TABLE_NAME='feedback_replies' THEN
        SELECT user_id INTO uid FROM feedbacks WHERE id=row_data.feedback_id;
      ELSIF TG_TABLE_NAME='cart_items' THEN
        SELECT user_id INTO uid FROM carts WHERE id=row_data.cart_id;
      ELSIF TG_TABLE_NAME='users' THEN
        uid:=row_data.id;
      ELSIF TG_TABLE_NAME='product_reviews' THEN
        IF NOT coalesce(OLD.is_approved,false) AND NOT coalesce(NEW.is_approved,false) THEN
          topic:='moderation';
        END IF;
        uid:=row_data.user_id;
      ELSIF TG_TABLE_NAME IN ('feedbacks','notifications','loyalty_accounts','loyalty_transactions','carts','favorites','addresses') THEN
        uid:=row_data.user_id;
      END IF;
      PERFORM pg_notify('grocery_live', json_build_array(topic,uid,branch)::text);
      RETURN NULL;
    END $$""")
    for table, (topic, fields) in TABLES.items():
        update = f"UPDATE OF {fields}" if fields else "UPDATE"
        op.execute(f"""CREATE TRIGGER grocery_live AFTER INSERT OR DELETE OR {update} ON {table}
            FOR EACH ROW EXECUTE FUNCTION grocery_live_event('{topic}')""")


def downgrade():
    for table in TABLES:
        op.execute(f"DROP TRIGGER IF EXISTS grocery_live ON {table}")
    op.execute("DROP FUNCTION grocery_live_event()")
