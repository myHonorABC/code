list1 = [1, 2, 1.2, 0.5, 'hello.py', "world"]
list1.append(1)
print("list1.append---", list1)
print("list1.count(1)---", list1.count(1))
list2 = ["a", "c"]
list1.extend(list2)
print("list1.extend(list2)---", list1)
print("list1.index('hello.py')---", list1.index('hello.py'))
list1.insert(3, 'xxx')
print("list1.insert(3, 'xxx')---", list1)
list1.remove(1)
print("list1.remove(1)---", list1)
del list1[4]
print("del list1[4]---", list1)
list1.pop(-1)
print("list1.pop(-1)---", list1)
list1.reverse()
print("list1.reverse()---", list1)
list3 = ['123', 'xyz', 'abc', 'zara']
print("list3---", list3)
list3.sort()
print("list3.sort()---", list3)
