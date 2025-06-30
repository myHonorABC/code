# 这是一个简单的猜数字游戏的Python实现

import random

# 初始化一个随机数字
number = random.randint(1, 100)

# 游戏循环
while True:
    # 提示用户输入一个数字，并尝试转换成整数
    try:
        guess = int(input("请输入一个数字（1-100）: "))
    except ValueError:
        print("无效输入，请输入一个整数。")
        continue

    # 判断用户输入的数字是否正确
    if guess == number:
        print("恭喜你，猜对了！")
        break  # 游戏结束
    elif guess < number:
        print("猜的数字小了。")
    else:
        print("猜的数字大了。")

# 游戏结束后，可以选择继续或退出
play_again = input("要继续玩吗？(y/n) ")
if play_again.lower() == 'y':
    number = random.randint(1, 100)  # 重新生成一个随机数字
    print("好的，下一轮你的目标是:", number)
else:
    print("谢谢玩家！再见！")