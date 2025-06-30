class Person:
    name = 'John'
    age = 20

    def __init__(self, name, age):
        self.name = name
        self.age = age

    @classmethod
    def class_method(cls, name, age):
        cls.name = name
        cls.age = age
        print(name, age)


p = Person('小明', 18)
print(p.name, p.age)
print(Person.name, Person.age)
Person.class_method('小刚', 21)
q = Person('小红', 16)
print(q.name, q.age)

