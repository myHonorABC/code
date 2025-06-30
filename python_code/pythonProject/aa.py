import random
import pandas as pd
from datetime import datetime, timedelta

# 生成随机数据
def generate_fake_data(num_records=500):
    data = []
    
    # 模拟用户ID（1000-1999）
    user_ids = list(range(1000, 2000))
    
    # 模拟支付方式
    payment_methods = ["支付宝", "微信支付", "信用卡", "借记卡", "货到付款"]
    
    # 生成时间范围（最近1年内的随机时间）
    start_date = datetime.now() - timedelta(days=365)
    
    for i in range(num_records):
        order_id = f"ORD{i+1:06d}"  # 格式如ORD000001
        user_id = random.choice(user_ids)
        order_amount = round(random.uniform(10, 1000), 2)  # 金额10-1000元，保留2位小数
        payment_method = random.choice(payment_methods)
        
        # 随机生成时间（最近1年内）
        random_days = random.randint(0, 365)
        create_time = (start_date + timedelta(days=random_days)).strftime("%Y-%m-%d %H:%M:%S")
        
        data.append([order_id, user_id, order_amount, payment_method, create_time])
    
    return data

# 生成数据
fake_data = generate_fake_data(500)

# 创建DataFrame
columns = ["order_id", "user_id", "order_amount", "payment_method", "create_time"]
df = pd.DataFrame(fake_data, columns=columns)
# 保存为CSV文件（可直接用Excel打开）
df.to_csv("order_data.csv", index=False, encoding="utf-8-sig")

print("数据已生成并保存为 order_data.csv")
