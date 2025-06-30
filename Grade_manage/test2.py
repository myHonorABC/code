class Person:
    def __init__(self, name, age):
        self.name = name
        self.__age = age


class Student(Person):
    def __init__(self, name, age, xuehao, class_n):
        Person.__init__(self, name, age)  # 继承了父类的对象属性(实例化属性)
        self.n = xuehao
        self.class_n = class_n


s = Student('小明', 20, 2023180015, '人工智能23301')
print(s.name)
p = Person('小红', 18)
print(p.name, p.age)
