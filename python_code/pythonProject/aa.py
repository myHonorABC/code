import random
import csv
from datetime import datetime, timedelta

# 定义支付方式
payment_methods = ['微信支付', '支付宝', '借记卡', '货到付款']

# 生成随机日期（在2024-2025年之间）
def random_date():
    start_date = datetime(2024, 1, 1)
    end_date = datetime(2025, 12, 31)
    delta = end_date - start_date
    random_days = random.randint(0, delta.days)
    random_date = start_date + timedelta(days=random_days)
    return random_date.strftime('%Y/%m/%d %H:%M')

# 生成500条订单数据
def generate_orders(num_orders=500):
    orders = []
    for i in range(1, num_orders + 1):
        order_id = f"ORD{str(i).zfill(6)}"
        user_id = random.randint(1000, 1999)
        order_amount = round(random.uniform(10, 1000), 2)
        payment_method = random.choice(payment_methods)
        create_time = random_date()
        orders.append([order_id, user_id, order_amount, payment_method, create_time])
    return orders

# 保存到CSV文件
def save_to_csv(orders, filename='orders.csv'):
    with open(filename, 'w', newline='', encoding='utf-8') as file:
        writer = csv.writer(file)
        writer.writerow(['order_id', 'user_id', 'order_amount', 'payment_method', 'create_time'])
        writer.writerows(orders)

# 生成并保存数据
orders = generate_orders(500)
save_to_csv(orders)

print("500条订单数据已生成并保存到orders.csv文件中。")