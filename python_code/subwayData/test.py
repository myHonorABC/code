import re


def remove_parentheses(s):
    return re.sub(r'\(.*?\)', '', s)


original_str = "首都舱线(3号航站楼-北新桥)"
cleaned_str = remove_parentheses(original_str)
print(cleaned_str)  # 输出: 首都舱线-北新桥

number = 123456789 / 100000.0
rounded_number = round(number, 7)
print(rounded_number)