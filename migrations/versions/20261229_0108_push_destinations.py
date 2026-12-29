"""Targeted staff alerts and links to customer messages."""

from alembic import op

revision = "20261229_0108"
down_revision = "20261227_0107"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Keep the previous handler for a reversible switch without rewriting existing jobs.
    # Only the public list of topics is safe to repeat on a lock screen.
    op.execute("""CREATE FUNCTION push_public_topic(subject text) RETURNS text LANGUAGE sql STABLE AS $$
        SELECT CASE WHEN jsonb_exists(
          (SELECT (mobile_home->'support_topics')::jsonb FROM store_settings ORDER BY id LIMIT 1), subject
        ) THEN '«'||left(subject,60)||'». ' ELSE '' END
    $$""")
    op.execute("""CREATE FUNCTION push_notice() RETURNS trigger LANGUAGE plpgsql AS $$
    DECLARE uid bigint; category text; heading text; msg text; link text; number text; topic text;
    BEGIN
      IF TG_TABLE_NAME='notifications' THEN
        IF NEW.type='campaign' THEN RETURN NEW; END IF;
        uid:=NEW.user_id; category:='inbox'; heading:=NEW.title;
        msg:=CASE WHEN NEW.message LIKE 'Причина: %' THEN
          'Откройте заказ, чтобы увидеть причину отмены и проверить оплату.' ELSE NEW.message END;
        link:=coalesce('/profile/orders/'||NEW.order_id,'/profile/notifications?notice='||NEW.id);
      ELSIF TG_TABLE_NAME='feedback_replies' THEN
        IF NOT NEW.from_support OR NOT (SELECT support FROM push_policy) THEN RETURN NEW; END IF;
        SELECT f.user_id,o.order_number,push_public_topic(f.subject) INTO uid,number,topic FROM feedbacks f
          LEFT JOIN orders o ON o.id=f.order_id AND o.user_id=f.user_id WHERE f.id=NEW.feedback_id;
        category:='support';
        heading:='Ответ по обращению #POB-'||lpad(NEW.feedback_id::text,greatest(6,length(NEW.feedback_id::text)),'0');
        msg:=coalesce('Заказ '||number||'. ','')||topic||'Прочитайте ответ поддержки в переписке.';
        link:='/feedback?ticket='||NEW.feedback_id;
      ELSE
        IF NEW.amount=0 OR NOT (SELECT loyalty FROM push_policy) THEN RETURN NEW; END IF;
        uid:=NEW.user_id; category:='loyalty';
        SELECT order_number INTO number FROM orders WHERE id=NEW.order_id AND user_id=uid;
        heading:=CASE WHEN NEW.transaction_type='refund' THEN 'Возврат бонусов'
                      WHEN NEW.amount>0 THEN 'Бонусы начислены' ELSE 'Бонусы списаны' END;
        msg:=coalesce('Заказ '||number||' · ','')||
             CASE WHEN NEW.amount>0 THEN '+' ELSE '' END||NEW.amount||' балл'||
             CASE WHEN abs(NEW.amount::bigint)%100 BETWEEN 11 AND 14 THEN 'ов'
                  WHEN abs(NEW.amount::bigint)%10=1 THEN ''
                  WHEN abs(NEW.amount::bigint)%10 BETWEEN 2 AND 4 THEN 'а' ELSE 'ов' END||
             '. Баланс и операции — в истории бонусов.';
        link:='/profile/loyalty';
      END IF;
      INSERT INTO push_jobs(user_id,device_id,subscription_id,event,kind,title,body,url)
        SELECT uid,device_id,subscription_id,category||':'||NEW.id,category,heading,msg,link FROM push_targets
        WHERE user_id=uid AND role='customer' AND (category<>'inbox' OR device_id IS NOT NULL)
        ON CONFLICT DO NOTHING;
      RETURN NEW;
    END $$""")
    for table in ("notifications", "feedback_replies", "loyalty_transactions"):
        op.execute(f"DROP TRIGGER push_insert ON {table}")
        op.execute(f"CREATE TRIGGER push_insert AFTER INSERT ON {table} FOR EACH ROW EXECUTE FUNCTION push_notice()")

    op.execute("""CREATE FUNCTION push_staff_order() RETURNS trigger LANGUAGE plpgsql AS $$
    DECLARE stage text; heading text; msg text; summary text; created boolean;
    BEGIN
      IF NEW.order_number='TEMP' THEN RETURN NEW; END IF;
      created:=TG_OP='INSERT' OR OLD.order_number='TEMP';
      summary:=CASE WHEN NEW.delivery_type='pickup' THEN 'Самовывоз' ELSE 'Доставка' END
        ||' · '||replace(NEW.final_price::text,'.',',')||' ₽. ';
      IF created AND coalesce((SELECT notify_admin_new_order FROM notification_settings ORDER BY id LIMIT 1),true) THEN
        stage:='new'; heading:='Новый заказ '||NEW.order_number;
        msg:=summary||CASE WHEN NEW.status='pending_payment' THEN 'Ожидается онлайн-оплата.'
                          ELSE 'Проверьте состав и подтвердите заказ.' END;
      ELSIF NOT created AND NEW.status='cancelled' AND NEW.status IS DISTINCT FROM OLD.status THEN
        stage:='cancelled'; heading:='Заказ '||NEW.order_number||' отменён';
        msg:=summary||'Остановите обработку. Причина отмены — в заказе.';
      ELSIF NOT created AND NEW.payment_status IS DISTINCT FROM OLD.payment_status AND NEW.payment_status='paid' THEN
        stage:='paid'; heading:='Заказ '||NEW.order_number||' оплачен';
        msg:=summary||'Платёж подтверждён. Проверьте этап выполнения заказа.';
      ELSIF NOT created AND NEW.payment_status IS DISTINCT FROM OLD.payment_status
        AND NEW.payment_status IN ('failed','cancelled','canceled')
        AND coalesce((SELECT notify_admin_payment_error FROM notification_settings ORDER BY id LIMIT 1),true) THEN
        stage:='payment'; heading:='Заказ '||NEW.order_number||' не оплачен';
        msg:=summary||'Платёж не прошёл. Проверьте его статус перед выдачей.';
      ELSIF NOT created AND NEW.payment_status IS DISTINCT FROM OLD.payment_status
        AND NEW.payment_status IN ('refunded','partial_refunded') THEN
        stage:=NEW.payment_status; heading:='Возврат по заказу '||NEW.order_number;
        msg:=CASE WHEN NEW.payment_status='refunded' THEN 'Платёж возвращён полностью.'
                  ELSE 'Возвращена часть платежа.' END||' Проверьте платежи по заказу.';
      ELSIF NOT created AND NEW.sync_status='error' AND NEW.sync_status IS DISTINCT FROM OLD.sync_status
        AND coalesce((SELECT notify_admin_1c_error FROM notification_settings ORDER BY id LIMIT 1),true) THEN
        stage:='sync'; heading:='Заказ '||NEW.order_number||' не передан в 1С';
        msg:='Проверьте причину ошибки и повторите синхронизацию в заказе.';
      END IF;
      IF stage IS NOT NULL THEN
        INSERT INTO push_jobs(user_id,device_id,subscription_id,event,kind,title,body,url)
        SELECT t.user_id,t.device_id,t.subscription_id,'staff-order:'||NEW.id||':'||stage,
               'staff-order',heading,msg,'/admin/orders/'||NEW.id
        FROM push_targets t JOIN users u ON u.id=t.user_id
        WHERE t.role IN ('admin','manager')
          AND (u.assigned_pickup_point_id IS NULL OR u.assigned_pickup_point_id=NEW.fulfilling_store_id)
        ON CONFLICT DO NOTHING;
      END IF;
      IF created OR NEW.status IS DISTINCT FROM OLD.status THEN
        IF NEW.status IN ('confirmed','paid') THEN
          INSERT INTO push_jobs(user_id,device_id,subscription_id,event,kind,title,body,url)
          SELECT t.user_id,t.device_id,t.subscription_id,'staff-pick:'||NEW.id,'staff-pick',
            'Соберите заказ '||NEW.order_number,summary||'Откройте список товаров и начните сборку.',
            '/admin/orders/assembly?order='||NEW.id
          FROM push_targets t JOIN users u ON u.id=t.user_id
          WHERE t.role='picker' AND (u.assigned_pickup_point_id IS NULL OR u.assigned_pickup_point_id=NEW.fulfilling_store_id)
          ON CONFLICT DO NOTHING;
        ELSIF NEW.status='assembled' AND NEW.delivery_type='delivery' THEN
          INSERT INTO push_jobs(user_id,device_id,subscription_id,event,kind,title,body,url)
          SELECT t.user_id,t.device_id,t.subscription_id,'staff-deliver:'||NEW.id,'staff-deliver',
            'Заказ '||NEW.order_number||' готов к доставке',summary||'Проверьте маршрут и возьмите заказ в доставку.',
            '/admin/orders/courier?order='||NEW.id
          FROM push_targets t JOIN users u ON u.id=t.user_id
          WHERE t.role='courier' AND (u.assigned_pickup_point_id IS NULL OR u.assigned_pickup_point_id=NEW.fulfilling_store_id)
          ON CONFLICT DO NOTHING;
        END IF;
      END IF;
      RETURN NEW;
    END $$""")
    op.execute("""CREATE TRIGGER push_staff AFTER INSERT OR UPDATE OF order_number,status,payment_status,sync_status
                  ON orders FOR EACH ROW EXECUTE FUNCTION push_staff_order()""")
    op.execute("""CREATE FUNCTION push_staff_feedback() RETURNS trigger LANGUAGE plpgsql AS $$
    DECLARE ticket bigint; heading text; suffix text;
    BEGIN
      IF NOT (SELECT support FROM push_policy) THEN RETURN NEW; END IF;
      IF TG_TABLE_NAME='feedbacks' THEN
        ticket:=NEW.id; heading:='Новое обращение '; suffix:='new';
      ELSE
        IF NEW.from_support THEN RETURN NEW; END IF;
        ticket:=NEW.feedback_id; heading:='Ответ клиента по обращению '; suffix:=NEW.id::text;
      END IF;
      INSERT INTO push_jobs(user_id,device_id,subscription_id,event,kind,title,body,url)
      SELECT t.user_id,t.device_id,t.subscription_id,'staff-feedback:'||ticket||':'||suffix,'staff-feedback',
        heading||'#POB-'||lpad(ticket::text,greatest(6,length(ticket::text)),'0'),
        coalesce('Заказ '||o.order_number||'. ','')||push_public_topic(f.subject)||
        'Откройте обращение, чтобы ответить покупателю.',
        '/admin/feedback?ticket='||ticket
      FROM push_targets t JOIN users u ON u.id=t.user_id JOIN feedbacks f ON f.id=ticket
      LEFT JOIN orders o ON o.id=f.order_id AND o.user_id=f.user_id
      WHERE t.role IN ('admin','manager') AND
        (u.assigned_pickup_point_id IS NULL OR u.assigned_pickup_point_id=o.fulfilling_store_id)
      ON CONFLICT DO NOTHING;
      RETURN NEW;
    END $$""")
    for table in ("feedbacks", "feedback_replies"):
        op.execute(f"CREATE TRIGGER push_staff AFTER INSERT ON {table} FOR EACH ROW EXECUTE FUNCTION push_staff_feedback()")


def downgrade() -> None:
    for table in ("orders", "feedbacks", "feedback_replies"):
        op.execute(f"DROP TRIGGER push_staff ON {table}")
    for table in ("notifications", "feedback_replies", "loyalty_transactions"):
        op.execute(f"DROP TRIGGER push_insert ON {table}")
        op.execute(f"CREATE TRIGGER push_insert AFTER INSERT ON {table} FOR EACH ROW EXECUTE FUNCTION push_on_event()")
    for fn in ("push_staff_order", "push_staff_feedback", "push_notice"):
        op.execute(f"DROP FUNCTION {fn}()")
    op.execute("DROP FUNCTION IF EXISTS push_public_topic(text)")
    op.execute("UPDATE push_jobs SET status='skipped' WHERE kind LIKE 'staff-%' AND status='pending'")
