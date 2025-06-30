dict1 = {'Name': '小明', 'Age': 19, 'Class': '人工智能'}
dict2 = dict()
print("dict1---", dict1)
print("dict2---", dict2)
print("dict1['Name']---", dict1['Name'])     # 访问字典里的值
dict1['Age'] = 20                            # 修改dict里的值
print("修改dict1['Age']---", dict1)
dict2['Name'] = '小红'                        # 在字典中新增键值对
dict2['Age'] = 18
print("字典中新增键值对dict2---", dict2)
del dict2['Name']                        # 删除键是Name的条目
print("删除dict2中'Name'条目---", dict2)
dict2.clear()                            # 清空字典的条目
print("清空字典条目---", dict2)
